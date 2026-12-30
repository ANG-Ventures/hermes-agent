"""Send a pool relay's seat binding back, so a conversation keeps its seat on another relay host (t_eaf51086).

A claude-pool relay names the seat that served a 2xx in ``x-pool-binding: <suffix>=<seat>`` and takes it back on the
conversation's next request as ``x-hermes-seat-hint``. The hint is a preference among the seats the relay finds
eligible, never a pin. Without it a request that lands on another relay host is routed as a new conversation: the
prompt cache is written again and every signed thinking block of the old seat is dropped.

Kept per (conversation, lane) and per suffix (the relay binds a conversation's Fable and other turns apart, so a side
fork on another model must not replace the main one's seat) in this process, by session id: an agent the gateway evicts and builds again keeps its
hint, and a fork that runs on its parent's session id shares it. Off: ``prompt_caching.relay_seat_hint: false``.
"""

from __future__ import annotations

import re
import threading
from collections import OrderedDict
from typing import Any, Iterable

from agent.fork_ext.relay_headers import _active_origin, _provider_of, _relay_origins_of, pooled_capability_face

POOL_BINDING_HEADER = "x-pool-binding"
SEAT_HINT_HEADER = "x-hermes-seat-hint"
_BINDING_RE = re.compile(r"[A-Za-z0-9|_-]{0,64}=[A-Za-z0-9][A-Za-z0-9._-]{0,63}")   # one entry: never a list
_MAX_CONVERSATIONS = 4096
_MAX_SUFFIXES = 4   # '', fable, tui, fable|tui: the relay reads at most 512 characters

_bindings: "OrderedDict[tuple[str, str], dict[str, str]]" = OrderedDict()   # -> {suffix: binding}
_lock = threading.Lock()


def _enabled() -> bool:
    from agent.conversation_loop import keep_tool_arg_order_flag   # the config-bool reader ("false"/"off"/0 too)
    from hermes_cli.config import load_config_readonly

    section = load_config_readonly().get("prompt_caching")
    return keep_tool_arg_order_flag(section.get("relay_seat_hint", True) if isinstance(section, dict) else True)


def _our_pool_lane(agent: Any) -> str:
    """The pooled relay lane this agent's request goes to, else ``""``: the lane's name AND its registered relay
    address, so a lane name pointed at another endpoint gets no hint. A pinned face names its own seat."""
    provider, origin = _provider_of(agent), _active_origin(agent)
    ours = pooled_capability_face(provider) and origin and origin in _relay_origins_of(frozenset({provider}))
    return provider if ours else ""


def _session_id(agent: Any) -> str:
    sid = getattr(agent, "session_id", None)
    return sid if isinstance(sid, str) else ""


def _by_suffix(values: Iterable[str]) -> dict[str, str]:
    return {value.partition("=")[0]: value for value in values}


def _store(sid: str, lane: str, *values: str, beneath: Iterable[str] = ()) -> None:
    """Keep ``values``; ``beneath`` fills only the suffixes neither they nor the conversation already hold."""
    with _lock:
        held = {**_by_suffix(beneath), **_bindings.pop((sid, lane), {}), **_by_suffix(values)}
        _bindings[(sid, lane)] = dict(list(held.items())[-_MAX_SUFFIXES:])
        while len(_bindings) > _MAX_CONVERSATIONS:
            _bindings.popitem(last=False)


def _bindings_of(agent: Any, lane: str) -> list[str]:
    """The conversation's last bindings; right after a compaction minted a new session id, the old id's."""
    sid = _session_id(agent)
    link = getattr(agent, "_compaction_parent", None)
    with _lock:
        found = _bindings.get((sid, lane))
        if found is None and isinstance(link, tuple) and len(link) == 2 and link[0] == sid:
            found = _bindings.get((link[1], lane))
        return list((found or {}).values())


def note_seat_binding(agent: Any, provider: str, headers: Any) -> None:
    """Remember the binding of a served main call. ``provider`` is the lane it was sent on; an answer without a
    usable binding keeps the last one."""
    value = headers.get(POOL_BINDING_HEADER) if isinstance(headers, dict) else None
    sid = _session_id(agent)
    if sid and provider == _our_pool_lane(agent) and isinstance(value, str) and _BINDING_RE.fullmatch(value):
        _store(sid, provider, value, beneath=_bindings_of(agent, provider))   # a compaction's old id: every suffix


def inherit_seat_binding(child: Any, parent: Any) -> None:
    """A fork child starts with its parent's binding: it replays the parent's blocks and reads the parent's cache."""
    lane, sid = _our_pool_lane(parent), _session_id(child)
    values = _bindings_of(parent, lane) if lane and sid else []
    if values:
        _store(sid, lane, *values)


def merge_seat_hint(agent: Any, api_kwargs: Any) -> Any:
    """Put the conversation's hint into ``api_kwargs['extra_headers']``; returns ``api_kwargs``."""
    lane = _our_pool_lane(agent)
    values = _bindings_of(agent, lane) if lane else []
    if values and isinstance(api_kwargs, dict) and _enabled():
        api_kwargs["extra_headers"] = {**dict(api_kwargs.get("extra_headers") or {}), SEAT_HINT_HEADER: ", ".join(values)}
    return api_kwargs
