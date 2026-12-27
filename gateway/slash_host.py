"""``/host``: pin a conversation or a chat to one computer (FAB-X2; spec v1 5.8).

    /host                 the pin in force and the computer this conversation is on
    /host <name>          pin this conversation
    /host <name> --chat   pin the whole chat
    /host clear           no pin: this chat runs on any host
    /host clear --force   the same, and the conversation runs here although its pool computer did not say it stopped;
                          for this handoff only: any later /host command in the chat (a refused one too), a turn on
                          a pool computer, or a turn of another conversation of the chat ends it

Allowed to whoever may use ``/model`` in the chat. No tool reaches this module: an agent cannot pin itself.
The whole command lives here; a new verb (card FAB-L2: ``hold``, ``move``) is one more row of ``_VERBS``.

A pin change is the move: the next message's turn sees that the session last ran elsewhere, has that computer give
the lease back, and runs on the pinned one after its process pulled the conversation (``fabric.session.stub``).
"""
from __future__ import annotations

import asyncio
import logging
import socket
from typing import TYPE_CHECKING, Any, Callable, Mapping, NamedTuple, Optional

from gateway import host_pin

logger = logging.getLogger(__name__)

USAGE = ("Usage: `/host` shows the pin, `/host <name>` pins this conversation (`--chat`: the whole chat), "
         "`/host clear` removes it (`--force`: run here although its pool computer did not confirm it stopped).")
_WHERE = {host_pin.SESSION: "this conversation", host_pin.CHAT: "this chat", host_pin.PROFILE: "the profile"}
_NEXT = "It applies from the next message; a running turn is not moved."
_RAN_HERE = ("The next message will be refused: this conversation ran in the gateway since it last ran on a pool "
             "computer, and those messages are not in the central copy. `/host clear` runs it here; `/new` starts "
             "a conversation that can be pinned.")
_NOWHERE = ("On no computer: its pool computer confirmed that it stopped this conversation, and no turn of it ran "
            "since.")
UNREADABLE = "The stored host pin for this conversation cannot be read. `/host clear` removes it."


def fleet_host_id(name: str) -> tuple[bool, Optional[str]]:
    """``(the fleet host list is readable here, the canonical id of *name* or None)``."""
    try:
        from hermes_cli import kanban_headroom
        from hermes_cli.fleet_placement import alloc_client
        table = kanban_headroom.load_table(alloc_client._fleet_root())
    except Exception:  # no host list on this computer: the name goes unchecked, and the reply says so
        logger.debug("/host: the fleet host list is not readable", exc_info=True)
        table = None
    return (False, None) if table is None else (True, table.declared_id(name))


def this_host(_session_key: str = "") -> str:
    """This computer's fleet name. Under ``placement.sessions: local`` every conversation is on it."""
    name = socket.gethostname()
    short = name.split(".")[0]
    return fleet_host_id(name)[1] or fleet_host_id(short)[1] or short


class _Call(NamedTuple):
    store: Any
    session_key: str
    config: Optional[Mapping[str, Any]]
    host_id: Callable[[str], tuple[bool, Optional[str]]]
    running_on: Callable[[str], str]
    force: Callable[[str], Optional[str]]
    ran_here: Callable[[str], bool]

    def next(self) -> str:
        """What a new pin does at the next message: the move, or the refusal the placed file already decides."""
        placed = host_pin.sessions_mode(self.config) == host_pin.FABRIC
        return _RAN_HERE if placed and self.ran_here(self.session_key) else _NEXT

    def note(self) -> str:
        if host_pin.sessions_mode(self.config) == host_pin.FABRIC:
            return ""
        return " `placement.sessions` is `local` for this profile, so a pin does nothing yet."


def _show(call: _Call) -> str:
    pin = host_pin.resolve(call.store, call.session_key, call.config)
    where = call.running_on(call.session_key)
    on = _NOWHERE if where == host_pin.LEFT else f"Running on {where}."
    if pin.host and pin.level:
        return f"Pinned to {pin.host} (set for {_WHERE[pin.level]}). {on}{call.note()}"
    if pin.cleared:
        return f"No host pin: cleared for this chat. {on}{call.note()}"
    return f"No host pin. {on}{call.note()}"


def _clear(call: _Call, words: list[str], flags: set[str]) -> str:
    if words or flags - {"--chat", "--force"}:
        return USAGE
    host_pin.clear(call.store, call.session_key)
    cleared = "Host pin cleared. This chat runs on any host. " + _NEXT
    if "--force" not in flags:
        return cleared
    far = call.force(call.session_key)
    if not far:
        return cleared + " This conversation is on no pool computer of this gateway, so there is nothing to force."
    return (f"{cleared} Forced: if {far} does not confirm that it stopped this conversation, the next message runs "
            f"here once {far} has been quiet for 45 s, without the last messages it wrote there.")


def _set(call: _Call, name: str, chat: bool) -> str:
    if host_pin.clean_host(name.lower()) is None:
        return f"{name} is not a host name. Pin not set."
    readable, host = call.host_id(name.lower())
    if readable and not host:
        return f"{name} is not a fleet host. Pin not set."
    host = host or name.lower()
    unchecked = "" if readable else " The fleet host list is not readable here, so the name was not checked."
    if not chat:
        if not host_pin.set_session_pin(call.store, call.session_key, host):
            return "This conversation has no session yet. Send a message, then pin it. Pin not set."
        return f"Pinned this conversation to {host}. {call.next()}{unchecked}{call.note()}"
    if not host_pin.set_chat_pin(call.store, call.session_key, host):
        return "This conversation has no chat to pin. `/host <name>` pins the conversation. Pin not set."
    own = host_pin.resolve(call.store, call.session_key, call.config)
    kept = (f" This conversation keeps its own pin, {own.host}."
            if own.level == host_pin.SESSION and own.host and own.host != host else "")
    return f"Pinned this chat to {host}. {_NEXT if kept else call.next()}{kept}{unchecked}{call.note()}"


#: verb -> handler(call, the words after the verb, the flags). A word that is not a verb is a host name.
_VERBS: dict[str, Callable[[_Call, list[str], set[str]], str]] = {"clear": _clear}


def run(args: str, *, store, session_key: str, config: Optional[Mapping[str, Any]] = None,
        host_id: Optional[Callable[[str], tuple[bool, Optional[str]]]] = None,
        running_on: Optional[Callable[[str], str]] = None,
        force: Callable[[str], Optional[str]] = lambda _session_key: None,
        unforce: Callable[[str], Optional[str]] = lambda _session_key: None,
        ran_here: Callable[[str], bool] = lambda _session_key: False) -> str:
    """Run ``/host <args>`` for *session_key* and return the reply. Blocking (two small store writes at most).
    ``host_id`` and ``running_on`` default to :func:`fleet_host_id` and :func:`this_host`; ``running_on`` answers
    ``host_pin.LEFT`` for a conversation on no computer. ``force`` lets the conversation run here without its pool
    computer's word, and answers that computer's name (None: it is on none); ``unforce`` withdraws that and answers
    the computer it was for (None: there was none). ``ran_here``: the next pinned message will be refused."""
    tokens = str(args or "").split()
    flags = {t.lower() for t in tokens if t.startswith("--")}
    words = [t for t in tokens if not t.startswith("--")]
    # Every /host command ends a force given before it, whatever it then does: the bare one, one that is refused
    # (a name that is no host, a word too many), and a new `clear --force`, which gives its own.
    withdrawn, given = unforce(session_key), []

    def forcing(key: str) -> Optional[str]:
        given.append(force(key))
        return given[-1]

    reply = _reply(_Call(store, session_key, config, host_id or fleet_host_id, running_on or this_host, forcing,
                         ran_here), tokens, words, flags)
    if withdrawn and not any(given):
        reply += f" The force for {withdrawn} is withdrawn; `/host clear --force` gives it again."
    return reply


def _reply(call: _Call, tokens: list[str], words: list[str], flags: set[str]) -> str:
    try:
        if not tokens:
            return _show(call)
        if not words:
            return USAGE
        verb = _VERBS.get(words[0].lower())
        if verb is not None:
            return verb(call, words[1:], flags)
        if len(words) != 1 or flags - {"--chat"}:
            return USAGE
        return _set(call, words[0], "--chat" in flags)
    except ValueError:  # host_pin.resolve: a stored pin that is not a host name; `clear` overwrites it
        return UNREADABLE


class GatewayHostCommandMixin:
    """``_handle_host_command`` for ``GatewayRunner``. Under ``placement.sessions: local`` it stores the pin and says
    that the pin does nothing yet."""

    if TYPE_CHECKING:
        async_session_store: Any

        def _check_slash_access(self, source, canonical_cmd: str, *alternatives: str) -> Optional[str]: ...
        def _session_key_for_source(self, source) -> str: ...

    async def _handle_host_command(self, event) -> str:
        source = event.source
        # Whoever may use /model in this chat may pin it; nobody else, whatever admitted the command.
        if denied := self._check_slash_access(source, "model"):
            return denied
        store = getattr(self, "session_store", None)
        if store is None:
            return "This gateway has no session store, so `/host` is not available here."
        args = event.get_command_args()
        if args.strip():
            # A first-message /host has no routing entry yet; give the pin a home (as /yolo does).
            await self.async_session_store.get_or_create_session(source)
        from gateway.fabric_turn import session_hosts
        from gateway.run import _load_gateway_config
        from hermes_constants import get_hermes_home
        home = get_hermes_home()
        # A gateway that restarted has made none yet, and a chat the placed file names can still be forced.
        hosts = session_hosts(self) if host_pin.placed_once(home) else None

        def running_on(session_key: str) -> str:
            entry = store.entry_for(session_key)
            on = hosts.where(entry.session_id, home) if hosts is not None and entry is not None else None
            return on or this_host()

        def force(session_key: str) -> Optional[str]:
            entry = store.entry_for(session_key)
            if hosts is None or entry is None:
                return None
            return hosts.force_local(session_key, entry.session_id, home)

        def unforce(session_key: str) -> Optional[str]:     # the chat's force, whichever of its sessions it names
            return hosts.unforce(session_key) if hosts is not None else None

        def ran_here(session_key: str) -> bool:
            entry = store.entry_for(session_key)
            return hosts is not None and entry is not None and hosts.ran_here(entry.session_id, home)
        return await asyncio.to_thread(
            run, args, store=store, session_key=self._session_key_for_source(source), config=_load_gateway_config(),
            running_on=running_on, force=force, unforce=unforce, ran_here=ran_here)
