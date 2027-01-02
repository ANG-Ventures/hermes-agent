"""Route kanban lifecycle lines: receipts to ``kanban.lifecycle_channel`` by default; HOME chat opt-in.

DEFAULT ``channel`` (t_eb8c6fd7, Ace ruling 2026-10-17 00:12, superseding 2026-10-02):
"I don't really want to hear about things that don't need me." A done /
ready-for-review / blocked line is a receipt, so it goes to the lifecycle channel
(#logs). What needs a human is not this module's job: a review_requested hand-off
wakes the owner (gateway/kanban_owner_wake.py, the notifier's own wake), and a
changes_requested line stays in the subscriber's chat (it is not a receipt kind).
The routing rule: an instruction to Apollo WAKES Apollo; only asks of Ace and loud
fails reach the chat; receipts go to #logs.

OPT-IN ``kanban.lifecycle_route: home`` (t_808bc8e6, Ace ruling 2026-10-02 17:30):
a done / ready-for-review / blocked / changes-requested line about a card goes to
the channel the card was born in (its home session's origin chat), not to
``kanban.lifecycle_channel`` (#logs). #logs is the fallback, used only when the
card has no resolvable home, with a one-word tag naming why:

* ``[no-home]``                     no session, an ``operator:`` pseudo-session, an
                                    unknown session, or a session with no chat
* ``[home-unreachable:<reason>]``   the gateway has no adapter for the home's
                                    platform, or the send to the home failed

With ``lifecycle_channel`` unset nothing here runs: lines stay in the
subscriber's chat, as before.
"""
from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Any, NamedTuple, Optional

logger = logging.getLogger(__name__)
ROUTE_HOME = "home"
ROUTE_CHANNEL = "channel"
# Kinds that follow the card home. changes_requested is new here: before this
# module it always stayed in the subscriber's chat, and it still does when the
# card has no home (it needs a human, never a log channel).
HOME_ROUTE_KINDS = frozenset({"completed", "review_requested", "blocked", "changes_requested"})
HOME_CACHE_MAX = 4096
HOME_CACHE_TTL = 600.0  # a session row written after the card's first tick is picked up
DEFAULT_HOME_DIGEST_SECONDS = 120
# state.db could not be read (lock, I/O, import): the home is UNKNOWN, not absent.
# Never cached; the notifier leaves the claim unacked so the next tick retries.
LOOKUP_FAILED = "lookup-failed"


class SessionLookupError(RuntimeError):
    """state.db could not be read. Distinct from a missing row (``None``)."""


class HomeTarget(NamedTuple):
    platform: str
    chat_id: str
    thread_id: str = ""

    @property
    def key(self) -> tuple[str, str]:
        return (self.platform, self.chat_id)


class HomeResolution(NamedTuple):
    """``target`` is None when the card has no home; ``reason`` says why."""
    target: Optional[HomeTarget]
    reason: str = ""


def home_from_row(session_id: Optional[str], row: Optional[dict]) -> HomeResolution:
    """state.db ``sessions`` row -> the home chat. Pure; no I/O."""
    sid = (session_id or "").strip()
    if not sid:
        return HomeResolution(None, "no-session")
    if sid.startswith("operator:"):
        return HomeResolution(None, "operator-home")
    if not row:
        return HomeResolution(None, "unknown-session")
    origin: Any = None
    raw = row.get("origin_json")
    if raw:
        try:
            import json as _json

            origin = _json.loads(raw)
        except (TypeError, ValueError):
            origin = None
    if not isinstance(origin, dict):
        return HomeResolution(None, "no-channel")
    platform = str(origin.get("platform") or "").strip().lower()
    chat_id = str(origin.get("chat_id") or "").strip()
    if not platform or not chat_id or platform in ("local", "cli", "tui", "api_server"):
        return HomeResolution(None, "no-channel")
    thread_id = str(origin.get("thread_id") or "").strip()
    if thread_id == chat_id:
        thread_id = ""  # a Discord thread IS the chat; no separate thread metadata
    return HomeResolution(HomeTarget(platform, chat_id, thread_id))


def same_chat(target: Optional[HomeTarget], platform: Any, chat_id: Any, thread_id: Any) -> bool:
    """True when ``target`` is the chat named by a sub row (t_d654c294).

    :func:`home_from_row` drops ``thread_id == chat_id`` (a Discord thread IS the
    chat) but ``kanban_notify_subs`` rows keep it, so both sides are normalised
    the same way here before comparing."""
    if target is None:
        return False
    chat = str(chat_id or "").strip()

    def _thread(t: Any, c: str) -> str:
        t = str(t or "").strip()
        return "" if t == c else t

    return (
        target.platform == str(platform or "").strip().lower()
        and str(target.chat_id) == chat
        and _thread(target.thread_id, str(target.chat_id)) == _thread(thread_id, chat)
    )


def recorded_chat(cid: str):
    from hermes_cli import conversations

    try:
        return conversations.get(cid)
    except conversations.ConversationStoreUnavailable as exc:
        raise SessionLookupError(str(exc)) from exc


def owner_unsettled(store, cid: str, hosted: set, card: dict, mode: str) -> bool:
    """The recorded chat is served here and has no owner only until the conversation store, or the session store,
    catches up. While the chat runs a session here, the store is what is behind: its wake does not age out either."""
    chat = recorded_chat(cid)
    if not chat or chat.state != "live" or chat.profile not in hosted or not chat.session_key:
        return False
    if store is not None and store.lookup_by_session_key(chat.session_key) is not None:
        if not all(item.get("held_new_session") for item in card["items"]):   # once, not at every tick
            logger.info("kanban owner-wake: %s waits for the conversation store to list the new session of %s",
                        card["task_id"], cid)
        for item in card["items"]:
            item["held_new_session"] = True
        return True
    return mode == "on" and bool(chat.current_session_id)


def chat_row(chat) -> dict:
    import json

    return {"session_key": chat.session_key, "profile_name": chat.profile,
            "origin_json": json.dumps({"platform": chat.platform, "chat_id": chat.chat_id,
                                       "thread_id": chat.thread_id})}


# On the board's home, for a forwarded call: the session it names, as its caller's session store has it
# (``kanban_coordinator._named_homes``): ``{session: {"row": row or None, "chat": the id of its conversation or None} |
# {"error": why}}``. ``row`` None: the caller's computer does not have the session, so it is looked for here.
forwarded_rows: dict[str, dict] = {}


def read_session_row(session_id: str, home: Optional[Path] = None) -> Optional[dict]:
    """Blocking, READ-ONLY state.db lookup (FleetReview #987); worker thread only.

    ``home`` is the profile home to read, the active one when None. Returns ``None`` when the read worked and no
    such session exists. A failed read raises :class:`SessionLookupError`, so a locked state.db never looks like
    no home."""
    if (sent := forwarded_rows.get(session_id)) is not None:
        if "error" in sent:
            raise SessionLookupError(sent["error"])
        if sent["row"] is not None:
            return sent["row"]
    try:
        from persistence_assembly import open_persistence_reader, profile_scope

        if sent is not None and not ((home or profile_scope().profile_dir) / "state.db").exists():
            return None         # the caller's computer does not have it, and no session was ever made on this one
        with open_persistence_reader(home or profile_scope().profile_dir) as store:
            record = store.sessions.get(session_id)
            return None if record is None else record.as_session_row()
    except Exception as exc:
        raise SessionLookupError(f"state.db lookup for {session_id} failed: {exc}") from exc


def session_owner_home(session_id: str) -> Optional[Path]:
    """The home of the profile that owns ``session_id``, which may not be the caller's; None when none does."""
    from hermes_cli.kanban_db_notify import owner_profile
    from hermes_cli.profiles import get_profile_dir

    owner = owner_profile(session_id)
    return get_profile_dir(owner) if owner else None


def read_owned_session_row(session_id: str) -> Optional[dict]:
    """:func:`read_session_row` from the profile that owns the session, else from the active one."""
    home = session_owner_home(session_id)
    return read_session_row(session_id, home) if home else read_session_row(session_id)


def read_routed_session_id(session_key: Optional[str], home: Optional[Path] = None) -> Optional[str]:
    """Blocking, READ-ONLY: the session the gateway routes ``session_key`` to now, or ``None``.

    ``home`` is the home of the profile that owns the chat, the active one when None. A key in a named profile's
    namespace was made by the default profile's multiplexed gateway, which keeps every served profile's routes in
    its own state.db; an ``agent:main`` key by the gateway that runs from ``home``.

    This is the chat's current session even after ``/resume``, which links no parent. A failed read
    raises :class:`SessionLookupError`."""
    if not session_key:
        return None
    try:
        import json

        from gateway.config import gateway_sessions_dir
        from persistence_assembly import open_persistence_reader, profile_scope
        from session_keys import profile_from_session_key
        from hermes_cli.profiles import get_profile_dir

        if (profile_from_session_key(session_key) or "default") != "default":
            home = get_profile_dir("default")
        home = home or profile_scope().profile_dir
        scope = str(gateway_sessions_dir(home).resolve())
        with open_persistence_reader(home) as store:
            entry = store.routing.load_routing_entries(routing_scope=scope).get(session_key)
        return json.loads(entry).get("session_id") if entry else None
    except Exception as exc:
        raise SessionLookupError(f"gateway route lookup for {session_key} failed: {exc}") from exc


class HomeCache:
    """Per-card cache keyed ``(board, task_id, session_id)``: a re-homed card
    (new session_id) misses and re-resolves on the next tick."""

    def __init__(self) -> None:
        self._d: dict[tuple, tuple[float, Optional[dict], HomeResolution]] = {}

    def get(self, board: str, task_id: str, session_id: Optional[str],
            now: Optional[float] = None) -> tuple[Optional[dict], HomeResolution]:
        import time as _time

        now = _time.time() if now is None else now
        key = (board or "", task_id, (session_id or "").strip())
        from hermes_cli import kanban_db as kb, kanban_db_notify

        if kanban_db_notify.homes_mode() == "on":
            # A merge or backfill does not change the session stamp. Don't reuse a cached route.
            import sqlite3

            try:
                cid = kb.recorded_card_chat(board, task_id)
                if cid:
                    chat = recorded_chat(cid)
                    row = chat_row(chat) if chat else None
                    return row, home_from_row(key[2], row)
            except (sqlite3.Error, OSError, SessionLookupError):
                return None, HomeResolution(None, LOOKUP_FAILED)
        hit = self._d.get(key)
        if hit is not None and now - hit[0] < HOME_CACHE_TTL:
            return hit[1], hit[2]
        sid = key[2]
        try:
            row = read_session_row(sid) if sid and not sid.startswith("operator:") else None
        except SessionLookupError:
            return None, HomeResolution(None, LOOKUP_FAILED)  # not cached: retried next tick
        res = home_from_row(sid, row)
        self._d.pop(key, None)
        self._d[key] = (now, row, res)
        while len(self._d) > HOME_CACHE_MAX:
            self._d.pop(next(iter(self._d)))
        return row, res


class Route(NamedTuple):
    """Where one lifecycle line goes. ``target`` None = the subscriber's chat."""
    target: Optional[tuple[str, str]]
    thread_id: str = ""
    fallback: Optional[tuple[str, str]] = None  # #logs, used if the home send fails
    tag: str = ""                               # set when target IS the fallback
    is_home: bool = False


def route_lifecycle_line(
    channel: Optional[tuple[str, str]], mode: str, kind: str, payload: Optional[dict],
    task: Any, home: Optional[HomeResolution],
) -> Route:
    """Pure routing decision for one event. ``channel`` = parsed
    ``kanban.lifecycle_channel`` (the fallback)."""
    from gateway.kanban_watchers import LIFECYCLE_CHANNEL_KINDS, lifecycle_channel_target

    if channel is None:
        return Route(None)
    if mode != ROUTE_HOME:
        return Route(lifecycle_channel_target(channel, kind, payload, task))
    if kind not in HOME_ROUTE_KINDS:
        return Route(None)
    if kind in LIFECYCLE_CHANNEL_KINDS and lifecycle_channel_target(channel, kind, payload, task) is None:
        return Route(None)  # needs_input block on a p>=100 card stays with the subscriber
    target = home.target if home is not None else None
    if target is not None:
        return Route(target.key, target.thread_id, channel, "", True)
    if kind not in LIFECYCLE_CHANNEL_KINDS:
        return Route(None)  # changes_requested with no home: subscriber chat, as before
    return Route(channel, "", None, "no-home")


def unreachable_tag(reason: Any) -> str:
    word = re.sub(r"[^a-z0-9_-]+", "-", str(reason or "send-failed").lower()).strip("-")[:32]
    return f"home-unreachable:{word or 'send-failed'}"


def tag_line(msg: str, tag: str) -> str:
    """Append ``[tag]`` to the message's first line (the digest compacts on it)."""
    if not tag:
        return msg
    head, sep, rest = (msg or "").partition("\n")
    return f"{head} [{tag}]{sep}{rest}"


_HEADER_RE = re.compile(r"^\s{0,3}#{1,6}\s+", re.M)
_BARE_URL_RE = re.compile(r"(?<![<(\[])\bhttps?://[^\s<>)\]]+")


def format_for_platform(platform: str, text: str) -> str:
    """Telegram homes: no markdown headers. Discord homes: links in <> (no embeds)."""
    p = (platform or "").lower()
    if p == "telegram":
        return _HEADER_RE.sub("", text)
    if p == "discord":
        return _BARE_URL_RE.sub(lambda m: f"<{m.group(0)}>", text)
    return text


def parse_route_mode(value: Any) -> str:
    """``home`` only when asked for; anything else (unset included) is ``channel`` (10-17 ruling)."""
    v = str(value or "").strip().lower()
    return ROUTE_HOME if v == ROUTE_HOME else ROUTE_CHANNEL


def resolve_route_config() -> tuple[str, int]:
    """(``kanban.lifecycle_route``, ``kanban.lifecycle_home_digest_seconds``). Errors -> defaults."""
    from gateway.kanban_lifecycle_digest import parse_digest_seconds

    try:
        from hermes_cli.config import load_config_readonly

        kcfg = (load_config_readonly() or {}).get("kanban") or {}
        if not isinstance(kcfg, dict):
            kcfg = {}
    except Exception:
        kcfg = {}
    raw = kcfg.get("lifecycle_home_digest_seconds", DEFAULT_HOME_DIGEST_SECONDS)
    return parse_route_mode(kcfg.get("lifecycle_route")), parse_digest_seconds(raw)


def home_lookup_failed(home: Optional[HomeResolution]) -> bool:
    return home is not None and home.target is None and home.reason == LOOKUP_FAILED


def send_failed(res: Any) -> Optional[str]:
    """None when ``res`` is a delivered send; else the one-word reason."""
    if getattr(res, "success", True) is False:
        return getattr(res, "error_kind", None) or "send-failed"
    return None
