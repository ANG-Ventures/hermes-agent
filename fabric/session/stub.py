"""The gateway's side of a chat turn that runs on the session's pinned pool host.

For a profile whose ``placement.sessions`` reads ``fabric`` and a conversation with a host pin, ``SessionHosts.run``
is the turn: it asks the coordinator for the session's lease on the pinned computer (``/session/grant``, through
``gateway.host_pin.admit``, for the pin the hand-over was decided for), starts or reuses the session process there (``fabric.session.host``, over the worker-loop
transport: one ssh connection, ``hermes_cli.kanban_loop_stub``'s home, environment and remote command), sends it the
turn and waits for its end.

**This gateway is the chat's holder** until a holder process runs (FAST-3): the session process's holds and frames
come back over the connection and pass ``fabric.connector.ownership.ChatOwnership``, the holder's own check, before
anything is sent. A frame under an epoch below the one the session is held at, from another computer, or for a session
that showed no grant is refused; the reply of a turn is the text of the frame that passed, never the text the process
reports beside it.

**A pin change moves the session.** The gateway remembers where each session last ran. A turn pinned elsewhere first
tells that computer the session leaves (it stops, waits for its rows to reach the central copy, and gives the lease
back), then asks the grant for the new one, whose process pulls the conversation before it runs. A computer that
answers that its rows are not in the copy yet keeps the lease, and the turn is refused: the new computer would answer
without them. A computer that does not answer is not waited for longer than ``LEAVE_WAIT_S``: the coordinator then
grants the new computer only after its own rule (75 s without a renewal, and 45 s of this holder not hearing the old
computer, which ``quiet_s`` gives), and the reply says that the last messages may be missing.

**A pin that is cleared, or the switch set back to ``local``,** ends the session on the computer it ran on before the
turn runs here. A computer that does not say it left (silent, or its rows not copied yet) keeps the chat: the turn is
refused and the next message asks again. ``/host clear --force`` runs it here once that computer was quiet for 45 s.

**Who may say that the session left** (the checked model: skill ``verify-session-placement``). Only the session
process whose hold for the session this holder last accepted: no other process ran a turn of it. A process started
since (another chat's, or after a dropped connection) is not asked, and the computer counts as silent. A gateway
that restarted remembers no process, and reads where the session ran from ``PLACED_FILE``: that computer is silent
too, so a turn runs here only by force, 45 s after the restart at the earliest. A force names the computer it was
given for, and any ``/host`` command or placed turn after it ends it. The line "its last messages may be missing"
is owed from a silent leave until a reply carried it (``SILENT_FILE``), also when the first turn on the new computer
never started; of every computer left so, and never in a reply from the computer it names.
**The placed file says what was confirmed, no more and no less.** A computer that said the session left is taken
out of it at once, also in a move whose new computer then never starts; a computer whose process answered that the
turn did not start, and whose hold for the session this holder never took, is not written as its place.
``PLACED_FILE`` in the profile home keeps, for every session that was placed, whether a turn of it ran in the gateway
since: those messages are in no copy, so such a session is not placed again. Neither is a chat that has messages and
was never placed: nothing copies a gateway-run chat yet.

**A turn the user stops** (the wait is cancelled, or the run is no longer current) sends ``stop`` to the computer.

Off: ``run`` returns None unless ``placement.sessions`` reads ``fabric`` and a pin is in force, and then nothing
here runs but the leave above, for a profile that placed a chat before.
"""
from __future__ import annotations

import asyncio
import json
import logging
import subprocess
import threading
import urllib.error
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Mapping, Optional

from fabric.connector.ownership import FENCED, KEYED_OPS, ChatOwnership
from fabric.lease import STOP_AFTER_S, http_post, sleep_counting_clock
from gateway import host_pin

logger = logging.getLogger(__name__)

GRANT_PATH = "/session/grant"
HELLO_WAIT_S = 90.0
LEAVE_WAIT_S = 90.0     # the far side waits 60 s for its rows to be copied before it gives the lease back
ENTRY = "fabric.session.host"
PLACED_FILE = host_pin.PLACED_FILE
#: In the profile home: session id -> the computers it left without their word (", " between two), until a reply
#: from another computer said so.
SILENT_FILE = "fabric-left-silent.json"
RAN_HERE = ""
#: In ``PLACED_FILE``: the session was placed, its computer confirmed that it left (stopped, rows in the central copy,
#: lease given back), and no turn of it ran since. It is on no computer. Not a host name: ``host_pin.clean_host``.
LEFT = "(left)"
_noting = threading.Lock()      # two chats placed in one instant: each note reads the other's

#: ``ssh_argv(host, commit) -> argv`` of the one connection that runs the session process on *host*.
SshArgv = Callable[[str, str], list[str]]


class HostUnavailable(RuntimeError):
    """The session process on the pinned computer did not start, or its connection ended. ``str()`` is the line."""


def was_placed(home: Path, name: str = PLACED_FILE) -> dict[str, str]:
    try:
        return json.loads((home / name).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}


def note_placed(home: Path, session_id: str, host: Optional[str], name: str = PLACED_FILE) -> None:
    """Note *host* for the session in the file *name*; None takes the session out of it."""
    with _noting:
        held = was_placed(home, name)
        if held.get(session_id) != host:
            held = {**held, session_id: host} if host is not None else {
                noted: value for noted, value in held.items() if noted != session_id}
            fresh = home / (name + ".new")
            fresh.write_text(json.dumps(held), encoding="utf-8")
            fresh.replace(home / name)


class _NoConnector:
    """What ``ChatOwnership`` plugs into when no connector serves links: this gateway is the only holder, and the
    session processes' frames reach it over their own connections."""

    def __init__(self) -> None:
        self.outbound: Any = None
        self.on_link_ready: Any = None
        self.handlers: dict[str, Any] = {}
        self.app = SimpleNamespace(router=SimpleNamespace(add_post=lambda *_args: None))

    def link_for(self, _host: str) -> None:
        return None


def pool_ssh_argv(host: str, commit: str) -> list[str]:
    """The connection to fleet pool host *host*, as a worker loop's: its worker login and the commit's generation."""
    from hermes_cli import kanban_db, kanban_worker_pool
    from hermes_cli.kanban_loop_stub import boot_remote, host_ssh_argv
    hosts, _warnings = kanban_worker_pool.load_pool(kanban_db.kanban_home() / "fleet")
    found = next((one for one in hosts if one.name.lower() == host.lower()), None)
    if found is None:
        raise HostUnavailable(f"{host} is not an enabled pool host. Nothing ran.")
    return host_ssh_argv(found, boot_remote(commit, ENTRY))


def session_env(home: Path) -> tuple[dict[str, str], list[str]]:
    """The session process's environment and which names are secrets: the profile's ``.env``, as a worker loop's."""
    from agent.secret_scope import build_profile_secret_scope
    from hermes_cli.kanban_loop_stub import _NEVER_SENT
    env = {name: value for name, value in build_profile_secret_scope(home).items()
           if name not in _NEVER_SENT and not name.startswith("HERMES_KANBAN_")}
    return env, sorted(env)


def left_silent(home: Path, session_id: str) -> list[str]:
    """The computers the session left without their word, of which no reply has spoken yet."""
    return [name for name in was_placed(home, SILENT_FILE).get(session_id, "").split(", ") if name]


def _owe(home: Path, session_id: str, host: str) -> None:
    """The session left *host* without its word. Beside what is owed already: a second silent leave must not take
    the first one's line away (model ``warning-replaced``)."""
    owed = [name for name in left_silent(home, session_id) if name != host]
    note_placed(home, session_id, ", ".join([*owed, host]), SILENT_FILE)


def _line(home: Path, session_id: str, host: str, replied: bool) -> str:
    """The computers a turn on *host* names in "its last messages may be missing". *host* lacks nothing of its own:
    the line is for the others (model ``warning-names-itself``). A reply carried it, and it is owed no more."""
    owed = left_silent(home, session_id)
    others = [name for name in owed if name.lower() != host.lower()]
    if owed and (replied or not others):
        note_placed(home, session_id, None, SILENT_FILE)
    return ", ".join(others)


def _send_quietly(process: _Process, message: Mapping[str, Any]) -> None:
    try:
        process.send(message)
    except OSError:     # the connection is gone, and the far process ends with it
        pass


class _Process:
    """One connection: the session process of one profile on one computer."""

    def __init__(self, host: str, proc: subprocess.Popen, answer: Callable[[_Process, dict], Any],
                 on_end: Callable[[_Process], None]) -> None:
        self.host, self.proc, self._answer, self._on_end = host, proc, answer, on_end
        self.ready, self._write, self.refusal = threading.Event(), threading.Lock(), ""
        self.boot = ""      # the far process's own name, from its hello: a process started later has another
        # health: allow HX012 -- the reader answers on the gateway's loop, which binds the profile
        threading.Thread(target=self._read, name=f"fabric-session-{host}", daemon=True).start()

    def send(self, message: Mapping[str, Any]) -> None:
        assert self.proc.stdin is not None
        with self._write:
            self.proc.stdin.write(json.dumps(message).encode() + b"\n")
            self.proc.stdin.flush()

    def _read(self) -> None:
        assert self.proc.stdout is not None
        try:
            for line in self.proc.stdout:
                self.send({"answer": self._answer(self, json.loads(line))})
        except (OSError, ValueError) as error:
            logger.warning("fabric session process on %s: the connection broke: %s", self.host, error)
        self._on_end(self)

    @property
    def alive(self) -> bool:
        return self.proc.poll() is None

    def close(self) -> None:
        if self.proc.stdin is not None:
            try:
                self.proc.stdin.close()
            except OSError:
                pass


class SessionHosts:
    """Every session process this gateway started, and the holder's table of who has which session."""

    def __init__(self, loop: asyncio.AbstractEventLoop, *, ssh_argv: SshArgv = pool_ssh_argv,
                 spawn: Callable[..., subprocess.Popen] = subprocess.Popen) -> None:
        self._loop, self._ssh_argv, self._spawn = loop, ssh_argv, spawn
        self._clock = sleep_counting_clock()
        self._started = self._clock()
        self._processes: dict[tuple[str, str], _Process] = {}       # (profile home, host) -> its connection
        self._where: dict[str, tuple[str, str]] = {}                # session id -> (profile home, host) it last ran on
        self._in_chat: dict[str, str] = {}                          # session key -> the session id it last ran
        self._starting = asyncio.Lock()                             # one start of a session process at a time
        self._turns: dict[str, dict[str, Any]] = {}                 # turn id -> {"done": future, "reply": text}
        self._leaving: dict[tuple[str, str], asyncio.Future] = {}   # (host, session id) -> its "released"
        self._forced: dict[str, str] = {}                           # session id -> the computer it is forced away from
        self._ran: dict[str, tuple[str, str]] = {}                  # session id -> (host, boot) whose hold was accepted
        self._ownership: Optional[ChatOwnership] = None

    # ---- the holder ----------------------------------------------------------------------------------------------

    def _holder(self, config: Mapping[str, Any]) -> ChatOwnership:
        if self._ownership is None:
            keys = json.loads(Path(config["fabric"]["central_copy"]["keys"]).expanduser().read_text(encoding="utf-8"))

            async def no_chat(_event: Mapping[str, Any], _line: str) -> None:
                return None

            async def reachable() -> bool:
                return True

            connector: Any = _NoConnector()     # the part of a connector that ``ChatOwnership`` uses
            self._ownership = ChatOwnership(connector, {key_id: bytes.fromhex(key) for key_id, key in keys.items()},
                                            self._passed, say=no_chat, coordinator_up=reachable)
        return self._ownership

    async def _passed(self, link: Any, frame: Mapping[str, Any]) -> dict[str, Any]:
        """The holder let the frame through: its text is the turn's reply, which the gateway's own path delivers. A
        turn takes the frame of its own session from the computer it was sent to, whatever turn id the frame names."""
        action = frame["action"]
        if action.get("op") not in KEYED_OPS:   # a read, which carries no frame header and passed no fence
            return {"success": False, "error": "only a sent message is a turn's reply"}
        turn = self._turns.get(action.get("message_uid") or "")
        if turn is None or (turn["host"], turn["session_id"]) != (link.gateway_id, action.get("session_id")):
            return {"success": False, "error": "no turn of this gateway waits for the frame"}
        turn["reply"] = action.get("content") or ""
        return {"success": True}

    def offer(self, host: str, platform: str, action: Mapping[str, Any]) -> asyncio.Future[dict[str, Any]]:
        """What the holder says to one outbound action that *host* sent (a hold or a frame); call on the loop."""
        assert self._ownership is not None, "a session process speaks only after a turn made the holder"
        header = action.get("frame_header")
        if isinstance(header, Mapping) and header.get("session_id") != action.get("session_id"):
            # The holder checks the header's session against the grants; the turn is found by the action's.
            refused: asyncio.Future[dict[str, Any]] = self._loop.create_future()
            refused.set_result({"success": False, "error": "the frame's header names another session", "code": FENCED})
            return refused
        link: Any = SimpleNamespace(gateway_id=host, fronts={platform: ""})
        return asyncio.ensure_future(self._ownership._outbound(link, {"action": dict(action), "platform": platform}))

    def where(self, session_id: str, home: Optional[Path] = None) -> Optional[str]:
        """The computer *session_id* last ran a turn on through this gateway; with *home*, as the hand-over sees it:
        a gateway that restarted reads it from the placed file."""
        found = self._where.get(session_id) if home is None else self._place(home, session_id)
        return found[1] if found else None

    def quiet_s(self, session_id: str, host: str) -> float:
        """How long this holder has not heard *host* for the session; one it never heard counts from its start."""
        if self._ownership is None:
            return self._clock() - self._started
        return self._ownership.quiet_s(session_id, host)

    def _place(self, home: Path, session_id: str) -> Optional[tuple[str, str]]:
        """(profile home, computer) the session is on: what this gateway remembers, else what the placed file says
        (a gateway that restarted)."""
        known = self._where.get(session_id)
        if known is None:
            noted = was_placed(home).get(session_id)
            known = (str(home), noted) if noted and noted != LEFT else None
        return known

    async def _not_started(self, home: Path, session_id: str, prior: tuple[Optional[tuple[str, str]], Optional[str]]) -> None:
        """Put back what this gateway remembered and what the placed file said before a turn that did not start."""
        if prior[0] is None:
            self._where.pop(session_id, None)
        else:
            self._where[session_id] = prior[0]
        await asyncio.to_thread(note_placed, home, session_id, prior[1])

    def force_local(self, session_id: str, home: Path) -> Optional[str]:
        """``/host clear --force``: the session may run here without its pool computer's word that it left, once
        that computer has been quiet for the lease's time. The computer's name, or None for a session on none. The
        force is for that computer and this handoff: ``unforce`` and a placed turn end it."""
        place = self._place(home, session_id)
        if place is None:
            self._forced.pop(session_id, None)
            return None
        self._forced[session_id] = place[1]
        return place[1]

    def unforce(self, session_id: str) -> Optional[str]:
        """Any other ``/host`` command: a force given before it is for a handoff that is no longer asked for. The
        computer it was for, or None."""
        return self._forced.pop(session_id, None)

    # ---- the connection's asks -----------------------------------------------------------------------------------

    def _on_loop(self, call: Callable[[], Any]) -> Any:
        async def run() -> Any:
            found = call()
            return await found if asyncio.isfuture(found) else found
        return asyncio.run_coroutine_threadsafe(run(), self._loop).result(60)

    def _answer(self, process: _Process, message: dict) -> Any:
        """On the connection's reader thread: one ask of the session process, answered."""
        op = message.get("op")
        if op == "hello":
            process.refusal, process.boot = str(message.get("error") or ""), str(message.get("boot") or "")
            process.ready.set()
            return None
        if op == "hold":
            return self._on_loop(lambda: asyncio.ensure_future(self._held(process, message)))
        if op == "frame":
            return self._on_loop(lambda: self.offer(process.host, str(message.get("platform") or ""), message["action"]))
        if op == "done":
            return self._on_loop(lambda: self._done(message))
        if op == "released":
            return self._on_loop(lambda: self._released(process.host, message))
        return None

    async def _held(self, process: _Process, message: dict) -> dict[str, Any]:
        """A hold of *process*, answered. A session whose hold the holder accepted is this process's: it runs a turn
        only after that, so no other process can say that the session left."""
        answer = await self.offer(process.host, str(message.get("platform") or ""), message["action"])
        for session_id, refusal in (answer.get("held") or {}).items():
            if not refusal:
                self._ran[session_id] = (process.host, process.boot)
        return answer

    def _done(self, message: dict) -> None:
        turn = self._turns.get(message.get("turn") or "")
        if turn is not None and not turn["done"].done():
            turn["answered"] = True     # the process's own word, not the end of its connection
            turn["done"].set_result(message.get("result") or {})

    def _released(self, host: str, message: dict) -> None:
        waiting = self._leaving.get((host, message.get("session_id") or ""))
        if waiting is not None and not waiting.done():
            waiting.set_result(message)

    def _ended(self, process: _Process) -> None:
        """The connection is gone: every turn and move that waits on it hears so."""
        def fail() -> None:
            for key, found in list(self._processes.items()):
                if found is process:
                    del self._processes[key]
            for turn in self._turns.values():
                if turn["process"] is process and not turn["done"].done():
                    turn["done"].set_result({"failed": True, "error": f"the connection to {process.host} ended"})
            for (host, _session_id), waiting in self._leaving.items():
                if host == process.host and not waiting.done():
                    waiting.set_result({"released": False})
        if not self._loop.is_closed():      # a gateway that is shutting down has nothing left that waits
            self._loop.call_soon_threadsafe(fail)

    # ---- starting a session process ------------------------------------------------------------------------------

    def _start(self, home: Path, profile: str, host: str, config: Mapping[str, Any], token: str) -> _Process:
        from hermes_cli.kanban_loop_stub import home_tar, runtime_commit
        from hermes_cli.kanban_provider_health import _usage_registry_path
        from hermes_cli.model_registry import slot_view
        import base64
        commit = runtime_commit() or ""
        env, secret_names = session_env(home)
        registry = _usage_registry_path()
        fabric = config.get("fabric") or {}
        start = {"commit": commit, "profile": profile, "env": env, "secret_names": secret_names,
                 "home": base64.b64encode(home_tar(home)).decode(), "slots": slot_view(),
                 "registry": registry.read_text(encoding="utf-8-sig") if registry.is_file() else "",
                 "root": (fabric.get("session_host") or {}).get("root") or "",
                 "coordinator": {"url": fabric["coordinator"]["url"], "token": token}}
        try:
            proc = self._spawn(self._ssh_argv(host, commit), stdin=subprocess.PIPE, stdout=subprocess.PIPE)
            process = _Process(host, proc, self._answer, self._ended)
            process.send(start)
        except OSError as error:
            raise HostUnavailable(f"The session process on {host} could not be started. Nothing ran.") from error
        return process

    async def _process(self, home: Path, profile: str, host: str, config: Mapping[str, Any], token: str) -> _Process:
        async with self._starting:      # two first turns for one computer start one process
            process = self._processes.get((str(home), host))
            if process is None or not process.alive:
                process = await asyncio.to_thread(self._start, home, profile, host, config, token)
                self._processes[str(home), host] = process
        if not await asyncio.to_thread(process.ready.wait, HELLO_WAIT_S):
            process.close()
            self._processes.pop((str(home), host), None)
            raise HostUnavailable(f"The session process on {host} did not start. Nothing ran.")
        if process.refusal:
            self._processes.pop((str(home), host), None)
            raise HostUnavailable(f"The session process on {host} did not start: {process.refusal}. Nothing ran.")
        return process

    # ---- a move ----------------------------------------------------------------------------------------------------

    async def _leave(self, session_id: str, key: Optional[tuple[str, str]] = None) -> str:
        """Tell the computer the session last ran on (*key*, else where this gateway remembers it) that it leaves,
        and wait for its lease to come back. Where it ran is kept until a turn of it runs elsewhere: a grant the
        coordinator refuses now is asked again with how long that computer has been quiet. The answer: ``"left"``
        (its rows are in the central copy, or this gateway ran it nowhere), ``"behind"`` (it stopped and keeps the
        lease: rows of it are not in the copy yet) or ``"silent"`` (it did not answer, its connection is gone, or
        the process there is not the one that ran the session: only that one is asked)."""
        key = key or self._where.get(session_id)
        if key is None:
            return "left"
        process = self._processes.get(key)
        if process is None or not process.alive or self._ran.get(session_id) != (process.host, process.boot):
            return "silent"
        waiting = self._leaving[process.host, session_id] = self._loop.create_future()
        try:
            await asyncio.to_thread(process.send, {"op": "end", "session_id": session_id})
            answer = await asyncio.wait_for(waiting, LEAVE_WAIT_S)
            logger.info("fabric session %s left %s: released=%s copied=%s", session_id, process.host,
                        answer.get("released"), answer.get("copied"))
            if "copied" not in answer or answer.get("boot", process.boot) != process.boot:
                return "silent"             # the connection ended while it was leaving, or another process answered
            return "left" if answer["copied"] else "behind"
        except (OSError, TimeoutError):
            logger.warning("fabric session %s: %s did not give it back; the coordinator's wait applies", session_id,
                           process.host)
            return "silent"
        finally:
            self._leaving.pop((process.host, session_id), None)

    # ---- a turn ----------------------------------------------------------------------------------------------------

    async def run(self, config: Mapping[str, Any], store: Any, session_key: str, *, home: Path, profile: str,
                  session_id: str, message: Any, context_prompt: str = "", platform: str = "",
                  chat: Optional[Mapping[str, str]] = None, token: str = "", has_history: bool = False,
                  cancelled: Callable[[], bool] = lambda: False, wait_s: float = host_pin.PIN_WAIT_S,
                  pin: Optional[str] = None) -> Optional[dict[str, Any]]:
        """Run one turn on the session's pinned computer. None when the turn is not placed (the switch is off, or no
        pin is in force): the caller runs it here, as today. Raises ``host_pin.PinnedHostUnavailable`` or
        ``HostUnavailable`` when the pinned computer cannot take it; nothing ran then. *pin* is the pin the caller
        already read and checked the profile against ("" for none); without it the pin is read here."""
        on = host_pin.sessions_mode(config) == host_pin.FABRIC
        if pin is None:
            pin = await asyncio.to_thread(lambda: host_pin.resolve(store, session_key, config).host) if on else ""
        if not pin:
            # The pin was cleared or the switch is off: the turn runs here, so the computer the session ran on stops
            # it first, and the messages from now on are in no copy. One conversation never runs on two computers:
            # until that computer says it left, the turn is refused and where it ran is kept, so the next message
            # asks again. Forced (`/host clear --force`), it runs here once this holder has not heard that computer
            # for the session for ``STOP_AFTER_S``: a session process stops itself 30 s after its holder's last
            # answer (``HOLDER_LOST_S``).
            place = await asyncio.to_thread(self._place, home, session_id)
            if place is not None:
                far = place[1]
                left = await self._leave(session_id, place)
                quiet = self.quiet_s(session_id, far)       # read after the ask: a hold it sent meanwhile counts
                is_forced = self._forced.get(session_id) == far
                if left != "left" and not (is_forced and quiet >= STOP_AFTER_S):
                    forced = (f" It is forced: {far} was last heard {quiet:.0f} s ago; send the message again in "
                              f"{STOP_AFTER_S - quiet:.0f} s." if is_forced else "")
                    raise HostUnavailable(
                        f"{far} has not confirmed that it stopped this chat, and one conversation never runs on two "
                        f"computers. Nothing ran. The next message asks {far} again. An operator can force it with "
                        f"`/host clear --force`: the chat then runs here once {far} has been quiet for "
                        f"{STOP_AFTER_S:.0f} s, without the last messages it wrote there.{forced}")
                self._forced.pop(session_id, None)
                self._where.pop(session_id, None)
                self._ran.pop(session_id, None)
                await asyncio.to_thread(note_placed, home, session_id, None, SILENT_FILE)
            if session_id in was_placed(home):
                note_placed(home, session_id, RAN_HERE)
            return None
        self._forced.pop(session_id, None)      # a force is for the handoff it was given for: a placed turn ends it
        before = was_placed(home).get(session_id)
        if before == RAN_HERE or (before is None and has_history):
            since = "since it last ran on a pool computer" if before == RAN_HERE else "before it was pinned"
            raise HostUnavailable(
                f"This chat ran in the gateway {since}, and those messages are not in the central copy: the pool "
                "computer would answer without them. Nothing ran. `/host clear` runs it here; `/new` starts a chat "
                "that can be pinned.")
        self._holder(config)
        earlier = self._in_chat.get(session_key)
        if earlier not in (None, session_id) and earlier in self._where:
            # After /new or a reset the chat's earlier session still holds it on its computer, and the holder gives a
            # chat to one session: that one leaves first.
            # A leave it confirms is written down: this gateway forgets the process, and a session the placed file
            # still named would count as on a silent computer when it is resumed (model `new-forgets-leave`).
            # Until it confirms, the process is remembered: a resumed session asks it again (`new-forgets-runner`).
            earlier_home, left = Path(self._where[earlier][0]), await self._leave(earlier)
            if left == "left":
                del self._where[earlier]
                self._ran.pop(earlier, None)
                await asyncio.to_thread(note_placed, earlier_home, earlier, LEFT)
        self._in_chat[session_key] = session_id
        was = await asyncio.to_thread(self._place, home, session_id)
        if was is not None and was[1].lower() != pin.lower():
            left = await self._leave(session_id, was)
            if left == "behind":
                raise HostUnavailable(
                    f"The last messages of this chat on {was[1]} have not reached the central copy, so {pin} would "
                    f"answer without them. Nothing ran. Send the message again in a minute; if this repeats, the "
                    f"sync loop on {was[1]} is not running. `/host {was[1]}` keeps the chat there.")
            if left == "silent":    # owed until a reply said it: the first turn on the new computer may never start
                await asyncio.to_thread(_owe, home, session_id, was[1])
            if left == "left":      # written down before the new computer is asked for: that one may never start,
                # and a gateway that restarts must not count the old one as silent (model `move-forgets-leave`)
                self._where.pop(session_id, None)
                self._ran.pop(session_id, None)
                await asyncio.to_thread(note_placed, home, session_id, LEFT)
        post = http_post(config["fabric"]["coordinator"]["url"], token)
        asked_at = [self._clock()]

        def ask(request: Mapping[str, Any]) -> Optional[dict[str, Any]]:
            asked_at[0] = self._clock()
            body = {"session_id": session_id, "host": request["pin"], "chat": chat is not None}
            if was is not None and was[1].lower() != pin.lower():
                body["holder_quiet_s"] = round(self.quiet_s(session_id, was[1]), 3)
            try:
                grant = post(GRANT_PATH, body)["grant"]
            except urllib.error.HTTPError as refused:
                logger.info("fabric session %s: no grant on %s yet: %s", session_id, request["pin"],
                            refused.read()[:300].decode(errors="replace"))
                raise
            return {"host": grant["host"], "grant": grant}

        # By the pin the handoff above was decided for: one read again here could name another computer, or none.
        placed = await asyncio.to_thread(lambda: host_pin.admit(
            {"session_id": session_id}, pin, ask, wait_s=wait_s, cancelled=cancelled))
        host, grant = placed["host"], placed["grant"]
        process = await self._process(home, profile, host, config, token)
        turn_id = uuid.uuid4().hex
        done: asyncio.Future[dict[str, Any]] = self._loop.create_future()
        turn = self._turns[turn_id] = {"done": done, "reply": "", "process": process, "host": host,
                                       "session_id": session_id}
        prior = (self._where.get(session_id), (await asyncio.to_thread(was_placed, home)).get(session_id))
        self._where[session_id] = (str(home), host)
        await asyncio.to_thread(note_placed, home, session_id, host)
        stop = {"op": "stop", "turn": turn_id, "session_id": session_id}
        try:
            await asyncio.to_thread(process.send, {
                "op": "turn", "turn": turn_id, "session_id": session_id, "grant": grant,
                "grant_age_s": self._clock() - asked_at[0], "message": message, "context_prompt": context_prompt,
                "platform": platform, "chat": dict(chat) if chat is not None else None,
                "has_history": has_history})
            while not done.done():
                await asyncio.wait({done}, timeout=1.0)
                if stop and not done.done() and cancelled():    # the run is no longer current: /stop, /new
                    await asyncio.to_thread(process.send, stop)
                    stop = {}
            result = done.result()
        except asyncio.CancelledError:      # the wait itself was cancelled: the far turn must not go on alone
            if stop:
                self._loop.run_in_executor(None, _send_quietly, process, stop)
            raise
        except OSError as error:
            raise HostUnavailable(f"The connection to {host} ended before the turn was sent. Nothing ran.") from error
        finally:
            del self._turns[turn_id]
        if result.get("failed") and turn.get("answered") and self._ran.get(session_id) != (host, process.boot):
            # The process says the turn did not start, and the holder never took a hold of it for the session: it
            # ran no turn there, so the session is where it was before (model `refusal-recorded-placed`).
            await self._not_started(home, session_id, prior)
        frame = result.get("frame") or {}
        if frame and not frame.get("success"):
            logger.warning("fabric session %s: the reply from %s was refused: %s", session_id, host, frame.get("error"))
        said = await asyncio.to_thread(_line, home, session_id, host, bool(turn["reply"]))
        return {**result, "host": host, "epoch": grant["epoch"], "final_response": turn["reply"], "left_silent": said}

    def close(self) -> None:
        for process in list(self._processes.values()):
            process.close()
