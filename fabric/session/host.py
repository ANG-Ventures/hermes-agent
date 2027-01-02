"""The session process on a pool host: it holds the lease, pulls the conversation and runs the turns.

Started by ``fabric.session.stub`` over the worker-loop transport (one ssh connection, one JSON line per message,
``hermes_cli.kanban_loop_remote.Link``). The first line is the start: the commit, the profile's derived home and
its environment, as a worker loop gets them. After it both sides write lines:

* the gateway sends ``{"op": "turn", ...}``, ``{"op": "stop", "session_id", "turn"}`` (the user stopped the turn) and
  ``{"op": "end", "session_id"}`` (the session is leaving);
* this process asks, and the gateway answers each ask: ``hello`` (with ``boot``, this process's own name: the
  gateway takes "the session left" only from the process whose hold it accepted), ``hold`` (the grants of the
  sessions that may work, every ``HOLD_EVERY_S``), ``frame`` (one outbound action with its frame header), ``began``
  (a turn's messages are noted as begun here: the gateway keeps them no more), ``done`` (a turn's end) and ``released`` (the answer to ``end``).

The fleet's files on a session host are under ``ROOT`` (``~/.hermes-worker/fabric``): ``sync.json`` is the sync
loop's config, and this process reads its ``host``, ``receiver``, ``keys`` and ``grants`` from it, so both agree. ``grants`` is a directory: this
process keeps ``<profile>.json`` in it, so the session processes of two profiles do not write over each other. The
profile's home is ``ROOT/homes/<profile>`` and must be one of ``sync.json``'s ``homes``: a turn whose rows nothing
copies is refused before it runs.

``python -m fabric.session.host prepare --profile NAME [--root DIR]`` makes that home and its store and has the store
stamp its writes (``fabric.sync prepare``), so the sync loop can be started with the home in its config before the
first turn. The process does the same at each start.

The lease (``fabric.lease.LeaseClient``, with the loop's ``grants`` file):

* a thread of its own (``lease_loop``) confirms every session this process holds once a second, ticks the client
  and stops a session whose holder is lost. Nothing on it waits for the connection: a network that hangs without
  closing stops the holds, and the sessions still stop on the lease's clock;
* a turn shows the holder its session's grant before it runs (the serving loop repeats that every ``HOLD_EVERY_S``): a
  frame of a session the holder has seen no grant of is refused, so a turn the holder does not take is not run;
* ``may_work`` is asked before each model call (``pre_api_request``) and each tool call (``pre_tool_call``). A model
  call that may not work interrupts the agent, which makes no request; a tool call is blocked. A delegate child
  spends its parent turn's lease; a call no running turn accounts for needs every lease held here, and at least one;
* the board's tools are refused: the pool host's gate does not judge them (its matcher leaves them to the Studio's
  gate, which a worker loop forwards them to and a session process does not);
* ``on_stop`` interrupts the agent: the turn ends;
* a session the holder link reads as LOST is stopped, and released once its turn has ended;
* a session that leaves gives its lease back only once the central copy holds its rows (``leave``);
* one process at a time is in a turn of a session on this home (``_turn_lock``): a process started after a dropped
  connection neither runs the session nor says it left while the earlier one is still in its turn.

A turn begins with ``fabric.sync.arrive``, before the grant is adopted: a lease epoch this home has not run the
session under pulls the conversation from the central copy before any agent is built for it. A conversation the
gateway has messages of, and that neither the central copy nor this home holds, is refused: it would start empty.

The home the gateway sends carries one shell hook, the pool host's gate, failing closed (``kanban_loop_stub.
derive_config``). ``register_gate`` registers it before the first turn; a process that could not runs none.

**A message runs here once.** The gateway names each message of a turn and what is in it (``fabric.session.
deliveries``: ids it gives again after its own restart). The ids whose turn began here are kept in the profile home
(``RAN_DIR``), written before the turn's first model call: until then it spent nothing, and a kill leaves the message to
run (a runtime that does not ask the hook there is noted before the agent is asked: ``_asks_before_model_calls``).
A gateway that was killed after its send cannot tell whether the message
arrived, and sends it again: a message of which every id is kept is left out of the turn, and a turn with no other message
runs nothing and answers ``already_ran``; every answer names the ids it left out (``left_out``). A session process that was killed leaves the file: the next one here
refuses the same id. An id is kept on the computer that began its turn, and does not move with the conversation.
"""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import stat
import sys
import threading
import time
import uuid
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, Optional

from fabric.lease import LeaseClient, http_post
from fabric.receiver.service import call
from fabric.session.deliveries import to_ask
from fabric.sync import arrive, home_lock
from fabric.sync.__main__ import _admin
from fabric.sync.pull import _acked, _unpushed
from gateway.relay.holder_link import HolderLink, framed
from hermes_cli.kanban_loop_remote import Link, LinkClosed, check_ready

try:
    import fcntl
except ImportError:     # not POSIX: no session process runs here
    fcntl = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)

ROOT = "~/.hermes-worker/fabric"
HOLD_EVERY_S = 5.0
COPIED_WAIT_S = 60.0    # how long a leaving session waits for the sync loop to copy its last rows
#: In the profile home: a file per session, a JSON list of the ids (``deliveries._parts``) whose turn began on this computer,
#: oldest first. The newest ``RAN_KEPT`` are kept: the gateway sends again only what it still holds unsent.
RAN_DIR = "fabric-ran"
RAN_KEPT = 512


def _ran_file(home: Path, session_id: str) -> Path:
    return home / RAN_DIR / hashlib.sha256(session_id.encode()).hexdigest()


def ran_before(home: Path, session_id: str) -> list[str]:
    """The ids of the session whose turn began on this computer."""
    try:
        return json.loads(_ran_file(home, session_id).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []


def note_ran(home: Path, session_id: str, ids: list[str]) -> None:
    """The turn of *ids* begins: they are on disk before a model is asked. Called under the session's turn
    lock, so one writer; the file is replaced whole, so a kill leaves the old list or the new one."""
    path = _ran_file(home, session_id)
    path.parent.mkdir(mode=0o700, exist_ok=True)
    fresh = path.with_name(path.name + ".new")
    with open(fresh, "w", encoding="utf-8") as out:
        json.dump([*ran_before(home, session_id), *ids][-RAN_KEPT:], out)
        out.flush()
        os.fsync(out.fileno())
    os.replace(fresh, path)


def _asks_before_model_calls(agent: Any) -> bool:
    """Whether the turn *agent* runs next asks ``Fence.before_model_call`` before it spends. The codex app-server
    runtime runs the whole turn in its own process and fires no such hook. The primary's runtime counts beside the
    live one: an agent a fallback moved off it goes back at the start of a turn."""
    primary = getattr(agent, "_primary_runtime", None) or {}
    return "codex_app_server" not in (getattr(agent, "api_mode", None), primary.get("api_mode"))


class SessionLink(Link):
    """The loop's link, read both ways: a line with ``op`` is the gateway's, any other answers this side's ask."""

    def __init__(self, rfd: int, wfd: int, on_message):
        super().__init__(rfd, wfd)
        self._on_message = on_message

    def _read(self, on_close) -> None:
        with contextlib.suppress(OSError, ValueError):
            for line in self._in:
                message = json.loads(line)
                if "op" in message:
                    self._on_message(message)
                else:
                    self._answers.put(message)
        self.closed = True
        self._answers.put(None)
        on_close()


def _descendants(agent: Any) -> set[str]:
    """The session ids of *agent*'s running delegate children, at any depth."""
    found: set[str] = set()
    for child in list(getattr(agent, "_active_children", None) or ()):
        found |= {getattr(child, "session_id", "") or ""} | _descendants(child)
    return found


class Fence:
    """``may_work`` at the two places a turn spends: asked by the agent's hooks, answered by the lease."""

    def __init__(self, lease: LeaseClient):
        self.lease = lease
        self.agents: dict[str, Any] = {}     # session id -> the agent whose turn runs now
        self.stopped: dict[str, str] = {}    # session id -> why the lease stopped its running turn
        self.begins: dict[str, Callable[[], None]] = {}     # session id -> what notes that its turn's messages began

    def _turn_of(self, session_id: str) -> Optional[str]:
        """The session whose running turn a call under *session_id* is part of: itself, or the turn it is a delegate
        child of."""
        if session_id in self.agents:
            return session_id
        for owner, agent in list(self.agents.items()):
            if session_id in _descendants(agent):
                return owner
        return None

    def owners(self, session_id: str) -> list[str]:
        """The sessions whose lease a call under *session_id* spends: its turn's; for a call no running turn accounts
        for (a child that outlived its turn), every session held here."""
        turn = self._turn_of(session_id)
        return [turn] if turn is not None else list(self.lease.sessions())

    def allows(self, session_id: str) -> bool:
        owners = self.owners(session_id)
        self.lease.confirm({sid: time.time_ns() // 1_000_000 for sid in owners if sid in self.agents})
        # Every owner is asked: ``may_work`` is also what stops a session whose time ran out.
        return bool(owners) and all([self.lease.may_work(sid) for sid in owners])

    def begin(self, session_id: str) -> None:
        """The running turn of *session_id* spends from now on. Once a turn."""
        note = self.begins.pop(session_id, None)
        if note is not None:
            note()

    def before_model_call(self, session_id: str = "", **_: Any) -> None:
        if self.allows(session_id):
            for owner in self.owners(session_id):
                try:
                    self.begin(owner)
                except (OSError, ValueError):   # unnoted it could run a second time: it asks no model
                    logger.exception("fabric session %s: that its turn began cannot be written down", owner)
                    self.stop(owner, "what ran here cannot be written down")
        else:
            for owner in self.owners(session_id):
                if not self.lease.may_work(owner):
                    self.stop(owner, "the lease does not allow a model call")
            if self._turn_of(session_id) is None:
                # No running turn's stop reaches this call: a delegate child that outlived its turn stops itself.
                from agent.subagents.registry import _active_subagents, _active_subagents_lock
                with _active_subagents_lock:
                    live = [record.get("agent") for record in _active_subagents.values()]
                for agent in live:
                    if agent is not None and agent.session_id == session_id:
                        agent.interrupt("fabric lease: no lease here covers this call", hard_cancel=True)

    def before_tool_call(self, session_id: str = "", tool_name: str = "", **_: Any) -> Optional[dict[str, str]]:
        if tool_name.startswith("kanban_"):
            return {"action": "block", "message": "The board's tools do not run in a chat on a pool computer: the "
                                                  "gate that judges them is on the gateway's computer."}
        if self.allows(session_id):
            return None
        return {"action": "block", "message": "This computer no longer holds the conversation's lease. Stop."}

    def stop(self, session_id: str, reason: str) -> None:
        """``LeaseClient``'s ``on_stop``: no new model call, no new tool call, the running turn ends (its delegate
        children with it: the agent's interrupt reaches them)."""
        agent = self.agents.get(session_id)
        logger.warning("fabric session %s stops: %s", session_id, reason)
        if agent is not None:
            self.stopped.setdefault(session_id, reason)
            agent.interrupt(f"fabric lease: {reason}", hard_cancel=True)

    def install(self) -> None:
        from hermes_cli.plugins import get_plugin_manager
        manager = get_plugin_manager()
        hooks = manager._hooks
        hooks.setdefault("pre_api_request", []).append(self.before_model_call)
        hooks.setdefault("pre_tool_call", []).append(self.before_tool_call)
        # A forced reload empties the hook table, these two checks with it, and wires the gate again from the
        # home's config.yaml, which the agent's shell can write. This process never reloads: a tool that asks
        # for one (a provider plugin it does not find) gets the plugins the process started with.
        load = manager.discover_and_load
        manager.discover_and_load = lambda force=False: load()  # ty: ignore[invalid-assignment]


class SessionHost:
    def __init__(self, link: SessionLink, start: dict, root: Path):
        self.link, self.profile, self.root, self.boot = link, start["profile"], root, start.get("boot") or ""
        self.home = root / "homes" / self.profile
        sync = json.loads((root / "sync.json").read_text(encoding="utf-8"))
        homes = {str(Path(home).expanduser().resolve()) for home in sync.get("homes") or ()}
        if str(self.home.resolve()) not in homes or not sync.get("grants"):
            raise SystemExit(f"session host: {root / 'sync.json'} must list {self.home} in \"homes\" and name "
                             "\"grants\": without both, this profile's rows are not copied under its lease")
        keys = {key_id: bytes.fromhex(key) for key_id, key in
                json.loads(Path(sync["keys"]).read_text(encoding="utf-8")).items()}
        key_id = next(iter(keys))
        self.name = sync["host"]
        self._receiver = (sync["receiver"], key_id, keys[key_id])
        self.holder = HolderLink(self._to_holder, self._frame_of)
        grants = Path(sync["grants"])
        if grants.is_file():
            raise SystemExit(f"session host: {grants} must be a directory (one grants file per profile), not a file")
        grants.mkdir(mode=0o700, exist_ok=True)
        self.fence = Fence(LeaseClient(
            self.name, http_post(start["coordinator"]["url"], start["coordinator"].get("token") or ""),
            holder_word=self.holder.word, on_stop=lambda sid, reason: self.fence.stop(sid, reason), keys=keys,
            grants_file=grants / f"{self.profile}.json"))
        self.lease = self.fence.lease
        self.chats: dict[str, Optional[dict]] = {}      # session id -> {"scope_id", "chat_id"} or None
        self.turns: dict[str, threading.Thread] = {}
        self.leaving: set[str] = set()
        self.stops: set[str] = set()                    # turn ids the user stopped
        self._agents: dict[str, Any] = {}
        self._lock, self._holding = threading.Lock(), threading.Lock()

    # ---- the holder link ---------------------------------------------------------------------------------------

    async def _to_holder(self, action: dict) -> dict:
        try:
            return self.link.request("hold", action=action)
        except LinkClosed:
            return {"success": False}

    def _frame_of(self, action: Mapping[str, Any]) -> Optional[tuple[str, int, str, int]]:
        grant = self.lease.grant(action["session_id"])
        return (action["session_id"], grant["epoch"], action["message_uid"], action["part"]) if grant else None

    @property
    def holder_link(self) -> HolderLink:    # what ``framed`` reads on an adapter
        return self.holder

    def lease_tick(self) -> None:
        """Once a second, on a thread that asks nothing of the connection: confirm, renew, and stop what ran out
        or lost its holder. A hold that never returns (a network that hangs without closing) does not delay it."""
        held = self.lease.sessions()
        self.lease.confirm({sid: time.time_ns() // 1_000_000 for sid, state in held.items() if not state["ended"]})
        self.lease.tick()
        for sid, state in held.items():
            if not (state["ended"] or state["stopped"] or sid in self.leaving) and self.holder.word(sid).value == "lost":
                self.lease.stop(sid, "the chat's holder is lost")

    def lease_loop(self) -> None:
        while not self.link.closed:
            try:
                self.lease_tick()
            except Exception:   # health: allow BLE001 -- the thread that stops sessions must outlive any one round
                logger.exception("fabric session host: a lease round failed")
            time.sleep(1.0)

    def tick(self, hold: bool) -> None:
        """The serving loop's round: what waits for the connection (holds, and the release of a stopped session)."""
        for sid, state in self.lease.sessions().items():
            if state["ended"] or sid in self.leaving:
                continue
            if state["stopped"] and state["stopped"] != "lease" and sid not in self.turns:
                self.leave(sid, wait_s=0.0)
        if hold:
            self.show_holds()

    def show_holds(self) -> dict:
        """Show the holder every session that may work here; its answer. One thread at a time: a hold replaces what
        the link knows of the last one."""
        with self._holding:
            holds = [{"grant": self.lease.grant(sid), "chat": self.chats.get(sid)}
                     for sid in self.lease.sessions() if self.lease.may_work(sid)]
            return asyncio.run(self.holder.hold(holds))

    def _turn_lock(self, session_id: str) -> Optional[Any]:
        """The session's turn on this home, taken: the open file to close when the turn is over. None while another
        process is in a turn of it (one whose connection dropped works on until it notices, 30 s at most)."""
        held = open(self.home / f"fabric-turn-{hashlib.sha256(session_id.encode()).hexdigest()[:24]}.lock", "ab")
        try:
            if fcntl is not None:
                fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            held.close()
            return None
        return held

    # ---- a session leaves --------------------------------------------------------------------------------------

    def _copied(self, session_id: str) -> bool:
        """Whether the central copy holds every row this home has of the session, and their summary tree. Versions
        are one store's own: only a copy this computer pushed under the grant it leaves with says anything about the
        rows here. The receiver's position counts rows; the loop acknowledges a version here once the tree that goes
        with it is there too. A session with no copy and no row here (its first turn failed before it wrote) lacks
        nothing."""
        position, grant = self._central("position", session_id), self.lease.grant(session_id)
        mine = position is not None and grant is not None and (
            position["host"], position["epoch"]) == (self.name, grant["epoch"])
        if grant is None or (position is not None and not mine):
            return False
        version = position["version"] if position is not None else 0
        with _admin(self.home, read_only=True).session_copy_reader(()) as reader:
            delta = reader.session_delta(session_id, after=version, max_bytes=1)
        if position is None:
            return delta is None
        return (delta is None or delta.version <= version) and _acked(self.home, session_id) >= version

    def leave(self, session_id: str, wait_s: float = COPIED_WAIT_S) -> dict:
        """End the session here: its turn stops, its last rows reach the copy, then the lease is given back. Rows
        that did not reach the copy in *wait_s* keep the lease here (``copied`` False): the computer the session moves
        to would pull a conversation without them. The next ``leave`` looks again."""
        self.leaving.add(session_id)
        try:
            self.lease.stop(session_id, "the session leaves this computer")
            turn = self.turns.get(session_id)
            if turn is not None:
                turn.join()
            with self._lock:
                self._close_agent(session_id)       # its last writes are rows too, and go out under the grant
            self.lease.ended(session_id)
            free = self._turn_lock(session_id)
            if free is None:    # an earlier process here is still in a turn of it: this one cannot speak for it
                return {"session_id": session_id, "released": False, "copied": False, "boot": self.boot}
            free.close()
            grant, deadline, copied = self.lease.grant(session_id), time.monotonic() + wait_s, False
            while grant is not None:
                with contextlib.suppress(OSError, ValueError):
                    copied = self._copied(session_id)
                if copied or time.monotonic() >= deadline:
                    break
                time.sleep(1.0)
            released = False
            if copied:
                with contextlib.suppress(OSError, ValueError):
                    released = self.lease.release(session_id)
            if released and grant is not None:
                asyncio.run(self.holder.hold([], release=[grant]))
            if grant is None:   # nothing was written under a grant of this process; an earlier one's rows count too
                with contextlib.suppress(OSError, ValueError):
                    copied = not _unpushed(self.home, _admin(self.home, read_only=True), session_id)
            return {"session_id": session_id, "released": released, "copied": copied, "boot": self.boot}
        finally:
            self.leaving.discard(session_id)

    # ---- a turn ------------------------------------------------------------------------------------------------

    def _close_agent(self, session_id: str) -> None:
        agent = self._agents.pop(session_id, None)
        if agent is not None:
            with contextlib.suppress(Exception):    # health: allow BLE001 -- an agent's teardown must not stop a move
                agent.close()

    def _central(self, name: str, session_id: str) -> Any:
        """The receiver's own answer: a fallback copy may be behind, and a pull makes its answer the conversation."""
        url, key_id, key = self._receiver
        return call(url, name, {"session_id": session_id}, key_id, key)

    def _pull(self, session_id: str, has_history: bool) -> Optional[dict]:
        copy = self._central("session", session_id)
        if copy is None and has_history and not self._history(session_id):
            raise RuntimeError("the gateway holds earlier messages of this conversation, and neither the central copy "
                               "nor this computer has them: it would start empty here")
        if copy is not None:    # for the pull: what the receiver filed beside this conversation (``pull._beside``)
            copy["filed"] = [[tail["epoch"], tail["rows"]] for tail in self._central("tails", session_id)
                             if tail["session_id"] == session_id]
        return copy

    def _tell_replaced(self, session_id: str, count: int) -> None:
        """The pull is about to replace *count* messages here that the conversation does not hold: this computer
        pushed them after the session had moved, and the receiver filed them beside it. The gateway owes the owner
        that line from now on; without its word nothing is replaced, and the turn does not start."""
        logger.warning("fabric session %s: the pull replaces %d message(s) here that the conversation lacks",
                       session_id, count)
        if not (self.link.request("replaced", session_id=session_id) or {}).get("noted"):
            raise RuntimeError("the gateway did not note that messages of this conversation on this computer are "
                               "replaced; nothing was replaced")

    def _agent(self, session_id: str, platform: str) -> Any:
        from gateway.run import (
            GatewayRunner, _current_max_iterations, _load_gateway_config, _resolve_gateway_model,
            _resolve_runtime_agent_kwargs)
        from run_agent import AIAgent
        from tools.toolsets import _get_platform_tools
        from hermes_cli.worker_session_store import WorkerSessionStore
        with self._lock:
            if session_id not in self._agents:
                config, runtime = _load_gateway_config(), _resolve_runtime_agent_kwargs()
                model = runtime.pop("model", None) or _resolve_gateway_model(config)
                for name in ("_fallback_notice", "capabilities", "command", "args"):
                    runtime.pop(name, None)
                store = WorkerSessionStore()
                fallback: Any = GatewayRunner._load_fallback_model()    # the chain, as the gateway's runner keeps it
                self._agents[session_id] = AIAgent(
                    model=model, **{name: value for name, value in runtime.items() if not name.startswith("_")},
                    max_iterations=_current_max_iterations(), quiet_mode=True, verbose_logging=False,
                    enabled_toolsets=sorted(_get_platform_tools(config, "cli")), session_id=session_id,
                    platform=platform, session_db=store, persistence=getattr(store, "persistence", None),
                    fallback_model=fallback,
                    reasoning_config=GatewayRunner._load_reasoning_config(model))
            return self._agents[session_id]

    def _history(self, session_id: str) -> list[dict]:
        from persistence_assembly import open_persistence, profile_scope
        store = open_persistence(profile_scope(home=self.home))
        return [message.as_openai_message() for message in store.messages.read_conversation(session_id)]

    def _repaired_history(self, session_id: str) -> tuple[list[dict], bool]:
        """The stored rows as a turn that runs at the gateway reads them, and whether they end in a tool call a
        kill left with no result. Such a call keeps its row and gets the "not known" result. The agent's repair
        before a request drops a bare one (here too, where no result can be told), and the message before it is
        the last row again.

        The repair joins the row that closed a cut turn (``_close_unanswered``) to the row of its dropped calls,
        which is not hidden: the placeholder would be a visible answer once the agent writes its rows back (a
        compaction does). The joined row is the hidden placeholder again."""
        from agent.agent_runtime_helpers_placeholders import _INTERRUPTED_PLACEHOLDER, hidden_interrupt_placeholder_row
        from session_rules.turns import repair_message_sequence
        history = self._history(session_id)
        after_calls = bool(history and history[-1].get("tool_calls"))
        repair_message_sequence(None, history, store_read=True)
        for row in history:
            if (row.get("role") == "assistant" and row.get("content") == _INTERRUPTED_PLACEHOLDER
                    and not row.get("tool_calls")):
                row.update(hidden_interrupt_placeholder_row())
        return history, after_calls

    def _close_unanswered(self, session_id: str, after_calls: bool) -> dict:
        """The conversation ends in a message no turn answered: its turn was ended here (a kill, a stop) before
        an answer was a row. The turn that begins has a message of its own, and the agent joins user rows that
        follow one another: the provider would be asked the old message again as part of the new one, though it
        is left out of the turn. The row a stopped turn of the agent ends with is written after it (hidden; the
        model is sent its placeholder). That row, as read back. A turn with no message of its own (the one a
        restart resumes) goes on with the unanswered one, as before.

        ``after_calls``: the stored rows end in tool calls a kill left with no result, and this row is stored
        after them. Every later read joins the two assistant rows and drops the calls; a row with nothing else
        is dropped whole, and the two messages follow one another again. The placeholder is then its content
        too, which the join keeps (a row of that content is one the agent's replay knows); ``_repaired_history``
        hides the joined row again."""
        from agent.agent_runtime_helpers_placeholders import hidden_interrupt_placeholder_row
        from persistence.conversation.messages import NewMessage
        from persistence_assembly import open_persistence, profile_scope
        row = {**hidden_interrupt_placeholder_row(), "finish_reason": "interrupted"}
        if after_calls:
            row["content"] = row["api_content"]
        open_persistence(profile_scope(home=self.home)).messages.append(session_id, NewMessage.from_live(row))
        return self._history(session_id)[-1]

    def _retain_refused(self, session_id: str, boundary_row_id: Optional[int]) -> None:
        """The provider refused the turn. The agent wrote its user row before that, and the owner of the transcript
        takes the turn out of what the model is sent (kept for display), as the gateway does for a turn it runs: a
        filter judges the whole thread, so every later turn here would be refused with it.

        Only the row the agent names, and only while the model is still sent it: the turn's first write can fail
        and the model is asked all the same, and the store takes the newest user turn for a row it is not given or
        cannot find, which is then an earlier, answered one."""
        from agent.turn_failure_copy import CONTENT_REFUSED_NOTICE
        from persistence.conversation.messages import ConversationRequest
        from persistence_assembly import open_persistence, profile_scope
        try:
            messages = open_persistence(profile_scope(home=self.home)).messages
            sent = {row.row_id for row in messages.read_conversation(
                session_id, ConversationRequest(include_row_ids=True)) if row.role == "user"}
            if boundary_row_id is None or boundary_row_id not in sent:
                logger.warning("fabric session %s: the refused turn has no row here (%r); nothing is taken out",
                               session_id, boundary_row_id)
                return
            messages.retain_refused_turn_for_display(
                session_id, notice=CONTENT_REFUSED_NOTICE, boundary_row_id=boundary_row_id)
        except Exception:   # health: allow BLE001 -- the refusal's text still goes to the user
            logger.warning("fabric session %s: the refused turn stays in the transcript", session_id, exc_info=True)

    def _began(self, session_id: str, names: list[str], turn: str) -> None:
        """The messages *names* of the turn begin: noted here, then told the gateway, which keeps them no more. The turn
        does not wait for that: one that is not heard is sent again, and left out. The thread that tells waits for the
        note: a process killed between the note and the model call leaves a message that never runs, and the start of a
        thread there takes up to 10 ms on a loaded computer."""
        over, noted = threading.Event(), []

        def tell() -> None:
            over.wait()
            if noted:
                with contextlib.suppress(LinkClosed):
                    self.link.request("began", turn=turn)
        # health: allow HX012 -- this process serves one profile home for its whole life
        threading.Thread(target=tell, name="fabric-began", daemon=True).start()
        try:
            note_ran(self.home, session_id, names)
            noted.append(True)
        finally:
            over.set()

    def turn(self, message: dict) -> None:
        session_id, grant, result = message["session_id"], message["grant"], {"failed": True}
        mine = None
        try:
            mine = self._turn_lock(session_id)
            if mine is None:
                raise RuntimeError("an earlier session process on this computer is still in a turn of this "
                                   "conversation; it stops within 30 s of losing its gateway. Send the message again")
            self.chats[session_id] = message.get("chat")
            sent_at = self.lease.now() - float(message.get("grant_age_s") or 0.0)
            # Before the grant is adopted: until then the grants file names the grant this computer held the session
            # under last, and the loop sends the rows it still has here under that one. The pull waits for them.
            # It is renewed meanwhile: a chat of 4,000 messages takes a minute to put in.
            with self.lease.arriving(grant, sent_at):
                pulled = arrive(self.home, session_id, grant["epoch"],
                                lambda sid: self._pull(sid, bool(message.get("has_history"))),
                                profile_name=self.profile, replaces=lambda count: self._tell_replaced(session_id, count))
            # Before the turn spends anything: the holder refuses a frame of a session that showed it no grant, and
            # a short turn ends before the serving loop's next hold. A hold the holder does not take ends it here.
            shown = self.show_holds()
            if not shown.get("success") or (shown.get("held") or {}).get(session_id, "no answer"):
                raise RuntimeError("the chat's holder did not take this computer's hold: "
                                   + str((shown.get("held") or {}).get(session_id) or "no answer"))
            if pulled:
                with self._lock:
                    self._close_agent(session_id)   # built on what this home held before the pull
            agent = self._agent(session_id, message.get("platform") or "cli")
            agent.ephemeral_system_prompt = message.get("context_prompt") or None
            self.fence.stopped.pop(session_id, None)
            self.fence.agents[session_id] = agent
            try:
                # The messages of the turn whose turn did not begin here before: a gateway that was killed after
                # its send sends the message again, and it is not run a second time.
                named = message.get("deliveries") or []
                new, names, asked = to_ask(self.home, named, ran_before(self.home, session_id))
                if message["turn"] in self.stops:    # stopped while the conversation was pulled
                    ran = {"interrupted": True}
                elif named and not new:
                    logger.warning("fabric session %s: every message of the turn began here before; nothing ran",
                                   session_id)
                    ran = {"already_ran": True}
                else:
                    history, after_calls = self._repaired_history(session_id)
                    # After the rows as repaired, not as stored: a dropped call leaves the message before it last.
                    if new and history and history[-1].get("role") == "user":
                        history.append(self._close_unanswered(session_id, after_calls))
                    if new:     # a turn that fails or is killed before its first model call began nothing
                        self.fence.begins[session_id] = lambda: self._began(session_id, names, message["turn"])
                        if not _asks_before_model_calls(agent):     # its tools can run before this process hears of it
                            self.fence.begin(session_id)
                    ran = agent.run_conversation(
                        user_message=asked if new else message["message"],
                        conversation_history=history)
                    if not ran.get("interrupted"):      # it answered without a model call
                        self.fence.begin(session_id)
            finally:
                self.fence.begins.pop(session_id, None)
                self.fence.agents.pop(session_id, None)
            if ran.get("failure_reason") == "content_policy_blocked":
                self._retain_refused(session_id, ran.get("refused_turn_boundary_row_id"))
            result = {name: ran.get(name) for name in ("api_calls", "completed", "interrupted", "failed", "error",
                                                       "failure_reason", "compression_exhausted",
                                                       "context_overflow", "already_ran")}
            # ``left_out``: the turn's verdict is not of these messages (the gateway's cleanup after a refusal).
            result.update(pulled=pulled, stopped=self.fence.stopped.pop(session_id, None),
                          left_out=[delivery["id"] for delivery in named
                                    if delivery["id"] not in {kept["id"] for kept in new}])
            reply = ran.get("final_response") or ""
            if reply and not ran.get("interrupted") and self.lease.may_work(session_id):
                action = {"op": "send", "session_id": session_id, "message_uid": message["turn"], "part": 0,
                          "chat_id": (message.get("chat") or {}).get("chat_id") or "", "content": reply}
                result["frame"] = self.link.request("frame", action=framed(self, action),
                                                    platform=message.get("platform") or "")
        except LinkClosed:
            return
        except Exception as error:  # health: allow BLE001 -- the gateway must hear of a turn that did not run
            logger.exception("fabric session %s: the turn failed", session_id)
            result = {"failed": True, "error": f"{type(error).__name__}: {error}"}
        finally:
            if mine is not None:
                mine.close()
            self.turns.pop(session_id, None)
            self.stops.discard(message["turn"])
        with contextlib.suppress(LinkClosed):
            self.link.request("done", turn=message["turn"], result=result)

    # ---- the gateway's messages --------------------------------------------------------------------------------

    def on_message(self, message: dict) -> None:
        """On the link's reader thread: never blocks on an ask of its own."""
        session_id = message.get("session_id") or ""
        if message["op"] == "turn" and session_id not in self.turns and session_id not in self.leaving:
            # health: allow HX012 -- this process serves one profile home for its whole life
            self.turns[session_id] = threading.Thread(target=self.turn, args=(message,), daemon=True)
            self.turns[session_id].start()
        elif message["op"] == "turn":
            threading.Thread(target=lambda: self.link.request("done", turn=message["turn"], result={  # health: allow HX012 -- as above
                "failed": True, "error": "the session is busy on this computer"}), daemon=True).start()
        elif message["op"] == "stop":
            agent = self.fence.agents.get(session_id)
            if session_id in self.turns:
                self.stops.add(message.get("turn") or "")
                if agent is not None:
                    agent.interrupt("stopped by the user")
        elif message["op"] == "end":
            threading.Thread(target=lambda: self.link.request(  # health: allow HX012 -- as above
                "released", **self.leave(session_id)), daemon=True).start()

    def serve(self) -> None:
        at = float("-inf")
        while not self.link.closed:
            now = time.monotonic()
            self.tick(hold=now - at >= HOLD_EVERY_S)
            if now - at >= HOLD_EVERY_S:
                at = now
            time.sleep(1.0)


def main() -> None:
    from hermes_cli.kanban_loop_remote import end_process_group
    host: list[SessionHost] = []
    link = SessionLink(os.dup(0), os.dup(1), lambda message: host[0].on_message(message))
    with open(os.devnull, "rb") as null:
        os.dup2(null.fileno(), 0)
    os.dup2(2, 1)
    with contextlib.suppress(PermissionError):
        # detached-spawn: ok -- no child: this process leads the group it ends itself when its connection closes
        os.setsid()  # windows-footgun: ok -- session hosts are POSIX
    start = link.read_start()
    check_ready(start)
    start["boot"] = uuid.uuid4().hex
    root = Path(start.get("root") or ROOT).expanduser()
    home = root / "homes" / start["profile"]
    home.mkdir(parents=True, exist_ok=True, mode=0o700)
    import base64
    import io
    import tarfile
    with tarfile.open(fileobj=io.BytesIO(base64.b64decode(start["home"])), mode="r:gz") as tar:
        tar.extractall(home, filter="data")
    os.environ.update(start["env"])
    os.environ.update(HERMES_HOME=str(home), TERMINAL_ENV="local", TERMINAL_CWD=str(home))
    from agent.redact_home_files import take_masks
    from hermes_constants import hermes_home_key
    take_masks(hermes_home_key(home), start.get("masks"), {name: start["env"][name] for name in start["secret_names"]})
    os.chdir(home)
    from terminal_backends.local_env_policy import LOOP_SECRET_NAMES_ENV
    os.environ[LOOP_SECRET_NAMES_ENV] = " ".join([*start["secret_names"], "HERMES_USAGE_REGISTRY"])
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s", stream=sys.stderr)
    link.watch(end_process_group)
    try:
        install_views(start)
        prepare(home)
        register_gate()
        host.append(SessionHost(link, start, root))
    except SystemExit as refusal:       # the gateway tells the user why, not only that it did not start
        link.request("hello", error=str(refusal))
        raise
    host[0].fence.install()
    link.request("hello", home=str(home), host=host[0].name, boot=start["boot"])
    # health: allow HX012 -- this process serves one profile home for its whole life
    threading.Thread(target=host[0].lease_loop, name="fabric-lease", daemon=True).start()
    host[0].serve()


def install_views(start: Mapping[str, Any]) -> None:
    """The gateway's model slots, model facts, lane plugin views and usage registry, where this process's resolver and
    plugins read them (``HERMES_HOME`` is set)."""
    from hermes_cli.kanban_loop_remote import REGISTRY
    from hermes_cli.model_registry import PLUGIN_VIEWS
    from hermes_constants import get_default_hermes_root, get_hermes_home
    root = get_default_hermes_root()
    if root != get_hermes_home():     # these files would replace this computer's own (Prism e72793d64ea1)
        raise SystemExit(f"fabric.session_host.root is inside {root} on this computer; set it to a directory outside")
    config = root / "config"
    config.mkdir(exist_ok=True)
    if config.resolve() != root.resolve() / "config":     # a link would lead the writes out of this home
        raise SystemExit(f"{config} on this computer is a link to {config.resolve()}; make it a directory")
    _replace(config / "model-slots.json", json.dumps({"slots": start["slots"]}))
    # Also when empty: an earlier start's file is still here (Prism 9d1d2f2b5e86).
    _replace(config / "model-meta.json", json.dumps({"models": start.get("meta") or {}}))
    for name in PLUGIN_VIEWS:
        if view := start.get("plugin_views", {}).get(name):
            _replace(config / name, json.dumps(view))
        else:       # an earlier start's file; without one the lane plugins use their own lists
            (config / name).unlink(missing_ok=True)
    if start["registry"]:
        _replace(config / REGISTRY, start["registry"])
        os.environ["HERMES_USAGE_REGISTRY"] = str(config / REGISTRY)


def _replace(path: Path, text: str) -> None:
    """``path`` becomes a file of its own. A link there is replaced, never written through: it can lead to this
    computer's own catalog (Prism 9d1d2f2b5e86). ``utils.atomic_write_text`` keeps the link and writes its target.
    It keeps the mode of the file it replaces; a new one, or one in a link's place, is 0600 (Prism 5cb84b1b537e)."""
    mode = 0o600
    with contextlib.suppress(FileNotFoundError):
        old = path.lstat().st_mode
        mode = stat.S_IMODE(old) if stat.S_ISREG(old) else mode
    fresh = path.with_name(f".{path.name}.{uuid.uuid4().hex}")
    with open(os.open(fresh, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as out:
        out.write(text)
    fresh.chmod(mode)
    os.replace(fresh, path)


def register_gate() -> None:
    """The home the gateway sent has one hook, the pool host's gate, failing closed. No turn runs without it."""
    from agent.shell_hooks import register_from_config
    from hermes_cli.config import load_config
    wired = register_from_config(load_config(), accept_hooks=True)
    if not any(spec.event == "pre_tool_call" for spec in wired):
        raise SystemExit("session host: the pool host's tool gate was not registered; no turn runs without it")


def prepare(home: Path) -> None:
    """The profile home of a session host: it exists, its store exists, and the store stamps its writes."""
    from persistence_assembly import open_persistence, profile_scope
    home.mkdir(parents=True, exist_ok=True, mode=0o700)
    open_persistence(profile_scope(home=home), eager=True)
    _admin(home, read_only=False).prepare_session_copy()
    with home_lock(home):   # the file exists from now on: a loop that may only read this home can still take the lock
        pass


if __name__ == "__main__":
    if sys.argv[1:2] == ["prepare"]:
        import argparse
        parser = argparse.ArgumentParser(prog="python -m fabric.session.host prepare")
        parser.add_argument("--profile", required=True)
        parser.add_argument("--root", default=ROOT)
        args = parser.parse_args(sys.argv[2:])
        prepare(Path(args.root).expanduser() / "homes" / args.profile)
        print(Path(args.root).expanduser() / "homes" / args.profile)
    else:
        main()
