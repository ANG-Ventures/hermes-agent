"""Where a gateway turn runs when it does not run in this process.

``run_off_host`` is the one question ``_run_agent_inner`` asks before it builds a local agent: a conversation pinned
to a pool host under ``placement.sessions: fabric`` runs there (``fabric.session.stub``), a gateway with a proxy URL
forwards to it, and anything else answers None and runs here, as today.
"""
from __future__ import annotations

import asyncio
import errno
import hashlib
import json
import logging
import os
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Optional

from gateway import host_pin, inbound_record
from utils import atomic_write_text

logger = logging.getLogger(__name__)

#: The coordinator's bearer token, in the profile's ``.env``; unset sends none.
TOKEN_NAME = "FABRIC_COORDINATOR_TOKEN"


def coordinator_token(config: Any) -> str:
    """The bearer token this gateway sends the coordinator: the profile's ``FABRIC_COORDINATOR_TOKEN``, else what
    ``fabric.coordinator.token_file`` holds. A gateway on the coordinator's own computer names the file the
    coordinator minted, so the token has one copy and is in no profile's ``.env``. A file that cannot be read,
    or that is not one token (a FIFO would hold the turn, a second line is no header value), sends none: the
    coordinator then refuses, and the chat is told so at once."""
    from agent.secret_scope import get_secret_str
    token = get_secret_str(TOKEN_NAME)
    named = ((config.get("fabric") or {}).get("coordinator") or {}).get("token_file")
    if token or not named:
        return token
    try:
        path = Path(str(named)).expanduser()
        if not path.is_file():
            raise OSError("it is not a file")
        with path.open(encoding="utf-8-sig") as file:
            words = file.read(4096).split()
        if len(words) != 1:
            raise ValueError("it does not hold one token")
        return words[0]
    except (OSError, ValueError, RuntimeError) as error:      # RuntimeError: a ``~user`` with no home
        logger.error("fabric: the coordinator's token file %s cannot be read: %s", named, error)
        return ""


def session_hosts(runner: Any) -> Any:
    """The runner's ``fabric.session.stub.SessionHosts``, made at the first placed turn."""
    hosts = getattr(runner, "_fabric_session_hosts", None)
    if hosts is None:
        from fabric.session.stub import SessionHosts
        hosts = runner._fabric_session_hosts = SessionHosts(asyncio.get_running_loop())
    return hosts


def _has_model_choice(runner: Any, session_key: str, source: Any) -> bool:
    """Whether the chat has a model of its own: a ``/model`` choice (or one that cannot be read), or its channel's
    override. The session process runs the profile's model, so such a turn is refused rather than answered by
    another model than the one chosen."""
    from gateway.run_turn_prepare import _channel_override
    if runner._session_model_override(session_key):
        return True
    channel = _channel_override(runner, source)
    if channel is not None and (channel.model or channel.provider):
        return True
    return runner._persisted_session_route_identity(session_key).state != "absent"


def _terminal_backend(config: Any) -> str:
    """The backend this profile's shell runs on in the gateway: ``local``, or the first other answer of the two the
    terminal tool can get. The config's own ``terminal.backend`` (``env_type`` in an old config) comes first, since
    a gateway that never bound a policy may not have carried it into its environment; then the ``TERMINAL_ENV`` the
    tool reads: the bound policy of a gateway that serves several profiles (the profile's `.env`, the launch
    environment, its config, the managed config), else the process's. A policy that cannot be read is not local."""
    from terminal_backends.terminal_scope import TerminalPolicyUnavailable, terminal_env
    from hermes_cli.terminal_env import normalize_terminal_mapping
    try:
        named = [terminal_env("TERMINAL_ENV", "local")]
    except TerminalPolicyUnavailable:
        return "one that cannot be read"
    terminal = normalize_terminal_mapping(config.get("terminal"))
    if terminal.get("backend") is not None:
        named.insert(0, terminal["backend"])
    backends = [str(name).strip().lower() for name in named]
    return next((backend for backend in backends if backend != "local"), "local")


def _refusal(config: Any) -> str:
    """Why no chat of this profile can run on a pool computer, or "". The session process runs the profile's shell
    as the pool login on the local terminal, behind the pool host's gate and no other hook
    (``kanban_loop_stub.derive_config``): a profile that sandboxes its terminal or gates it with hooks of its own
    would run without either. The fleet's own tool gate is not such a hook: the pool host's gate takes its place
    there, as it does for a worker loop (``kanban_loop_stub.only_fleet_gate``)."""
    from hermes_cli.kanban_loop_stub import only_fleet_gate
    backend = _terminal_backend(config)
    if backend != "local":
        named = f"`{backend}`" if backend != "one that cannot be read" else backend
        return (f"This profile's terminal backend is {named}, not `local`, and a chat on a pool computer runs its "
                "commands there as the pool's login, outside that sandbox. Nothing ran. `/host clear` runs the chat "
                "here.")
    if config.get("hooks") and not only_fleet_gate(config["hooks"]):
        return ("This profile has `hooks` other than the fleet's tool gate, and a chat on a pool computer runs "
                "behind the pool computer's gate only. Nothing ran. `/host clear` runs the chat here.")
    return ""


#: In the profile home: a file per session (named as its markers) with one JSON line per message of the chat that
#: was accepted for a pool computer and not sent there yet. The wait for the computer can take minutes, and a
#: gateway that is killed in it has the message nowhere else: no transcript holds it before it is sent. A line
#: leaves the file when its message is sent and is a row of the gateway's record, or refused to the user. One that
#: was sent and whose row the store could not write yet stays, marked ``sent``: it waits for its row only.
WAITING_DIR = "fabric-waiting"
#: One writer of a waiting file at a time: a stopped turn's release runs on a thread the stop does not end, and
#: the next turn's message must not be appended between its read and its rewrite.
_waiting_lock = threading.Lock()


def _waiting_file(home: Path, session_id: str) -> Path:
    return home / WAITING_DIR / hashlib.sha256(session_id.encode()).hexdigest()


def waiting(home: Path, session_id: str) -> list[dict]:
    """The messages of the session that wait to be sent, oldest first. A line that is no entry (a write a kill
    cut short) is none."""
    try:
        lines = _waiting_file(home, session_id).read_text(encoding="utf-8-sig").splitlines()
    except FileNotFoundError:
        return []
    held = []
    for line in lines:
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if isinstance(entry, dict) and isinstance(entry.get("row"), dict) and entry.get("owner"):
            held.append(entry)
    return held


def hold(home: Path, session_id: str, entry: Optional[dict]) -> list[dict]:
    """*entry* is on disk before its turn waits for a computer; the answer is every message that waits, it last.
    None adds nothing: the turn a restart resumes brings no message of its own."""
    with _waiting_lock:
        # An event that is delivered again while its first delivery still waits (same owner) is one message.
        if entry is not None and entry["owner"] not in {kept["owner"] for kept in waiting(home, session_id)}:
            path = _waiting_file(home, session_id)
            path.parent.mkdir(mode=0o700, exist_ok=True)
            held = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
            try:    # on a line of its own, also after a line a kill cut short
                left = ("\n" + json.dumps(entry) + "\n").encode()
                while left:     # all of it, or OSError: half a line is no entry, and nobody would know
                    wrote = os.write(held, left)
                    if wrote <= 0:
                        raise OSError(errno.EIO, "the waiting file took none of the entry")
                    left = left[wrote:]
                os.fsync(held)
            finally:
                os.close(held)
        return waiting(home, session_id)


def _rewrite(home: Path, session_id: str, left: list[dict]) -> None:
    """The waiting file holds *left* and nothing else. ``_waiting_lock`` held."""
    path = _waiting_file(home, session_id)
    if left:
        atomic_write_text(path, "".join(json.dumps(entry) + "\n" for entry in left), mode=0o600)
    else:
        path.unlink(missing_ok=True)


def release(home: Path, session_id: str, owners: Any, unsent: bool = False) -> None:
    """The entries *owners* wait no more: their rows are written, or they were refused to the user (*unsent*: one
    that was sent all the same waits on for its row)."""
    with _waiting_lock:
        _rewrite(home, session_id, [entry for entry in waiting(home, session_id)
                                    if entry["owner"] not in owners or (unsent and entry.get("sent"))])


def _keep_sent(home: Path, session_id: str, entries: list[dict]) -> None:
    """*entries* were sent and their rows are not written: on disk until they are, also one that was let go (a
    stop) while its send returned, and never sent again."""
    with _waiting_lock:
        sent = {entry["owner"]: {**entry, "sent": True} for entry in entries}
        held = [sent.pop(entry["owner"], entry) for entry in waiting(home, session_id)]
        _rewrite(home, session_id, held + list(sent.values()))


def _revision(inbound_message_id: Optional[str]) -> Optional[str]:
    """The platform's name of the edit this turn's message is (``MessageEvent.edit_revision``: the same when the
    platform delivers the edit again); None for a message as it was first sent."""
    from gateway.session_context import _SESSION_TURN_EVENT
    event = _SESSION_TURN_EVENT.get()
    if not inbound_message_id or str(getattr(event, "message_id", None)) != inbound_message_id:
        return None
    return getattr(event, "edit_revision", None)


def _entry(session_id: str, message: Any, inbound_message_id: Optional[str], persist: Optional[dict],
           revision: Optional[str] = None) -> Optional[dict]:
    """What is kept of a turn's message while it waits: the row the gateway's record gets when it is sent (the row
    a turn that runs here writes at its start, and the mark by which every later writer knows it is written), and
    the text the computer is sent. None for a turn with no text of its own. The mark is the platform's id of the
    message where it has one, else what its adapter names the delivery by (*persist*'s ``delivery_id``: Signal and
    SimpleX): the platform delivers a message again when the gateway died before it answered, and that is the
    same message, not a second one. An edit of a message is a message of its own, with its own mark: its own row,
    its own wait, its own run on the computer. The platform's name of the edit (*revision*; Slack's comes as
    ``delivery_id``) tells it apart, and so do its words (*persist*'s ``words``: what the sender wrote, as the
    turn's caller has it before anything is put before or into it), for a platform that sends an edit under the
    message's id and names no revision. Never the text the model is sent: that holds what an ``@file:`` reference read, a skill
    loaded for a new session, a picture's description, and the same message delivered again can get another.
    Row and text are masked as the agent of a turn that runs here masks them (the setting of the profile in
    scope: the chat's)."""
    if not message:
        return None
    persist = persist or {}
    shown = message if persist.get("message") is None else persist["message"]
    content, message = inbound_record.row_content(shown, turn=message), inbound_record.row_content(message, turn=shown)
    words = persist.get("words")
    delivery_id = persist.get("delivery_id")
    delivered = inbound_message_id or delivery_id
    named = (f"{session_id}\n{inbound_message_id or ''}" + (f"\n{revision}" if revision else "")
             + (f"\ndelivery {delivery_id}" if delivery_id else "")
             + (f"\n{hashlib.sha256(words.encode()).hexdigest()}" if isinstance(words, str) else ""))
    owner = "placed-" + (hashlib.sha256(named.encode()).hexdigest()[:32] if delivered else uuid.uuid4().hex)
    row = {"role": "user", "content": content,
           "timestamp": persist.get("timestamp") or time.time(),
           "display_metadata": {**(persist.get("display_metadata") or {}), "gateway_input_owner": owner}}
    if persist.get("display_kind"):
        row["display_kind"] = persist["display_kind"]
    if inbound_message_id:
        row["message_id"] = str(inbound_message_id)
    return {"owner": owner, "message": message, "row": row}


def _delivery(entry: dict) -> dict[str, str]:
    """How the pool computer is told of a waiting message: its text, and an id that a restart of this gateway
    gives it again: the mark it waits under, which is on disk (``_entry``)."""
    return {"id": entry["owner"], "message": entry["message"]}


def _stamp_event(owner: str) -> None:
    """The turn's event names the row its message has in the gateway's record: the writer of a turn that ended
    in an error has the event and not the turn's result, and writes the message itself when it finds no mark."""
    from gateway.session_context import _SESSION_TURN_EVENT
    event = _SESSION_TURN_EVENT.get()
    if event is not None and not getattr(event, "placed_input_owner", None):
        event.placed_input_owner = owner


#: The line of a message that is refused because ``host_pin.placed_once`` could not look.
PLACED_UNKNOWN = ("The record of where this profile's chats ran (`fabric-placed.json` in the profile home) cannot be "
                  "looked at, so it cannot be told whether a pool computer still works on this chat. Nothing ran.")


def owed_text(owed: list, host: str = "") -> str:
    """The owner's message for *owed* (``fabric.session.stub.all_owed``); *host*: the pool computer whose reply
    follows it, "" when the turn runs in the gateway."""
    from fabric.session.stub import owed_line, silent_hosts
    silent = silent_hosts(owed)
    read = f" from what {host} read" if host else ""
    return " ".join(part for part in (
        f"({silent} did not answer when this chat left it: its last messages may be missing{read}.)" if silent else "",
        owed_line(owed)) if part)


def fold_unseen(folded: Any) -> str:
    """What the confirmation of a `/merge` adds when its target runs on a pool computer (*folded*: what the fold's
    append found, ``host_pin.Outside``): the summary is in the gateway's record only, whatever the confirmation
    says of the target's context. "" for a target that is the gateway's."""
    on = getattr(folded, "unseen_on", None)
    if on is None:
        return ""
    return (f"\n\n(That conversation runs on {on or 'a pool computer'}, which does not have the summary: its answers "
            "from there are without it. `/host clear` in that conversation runs it here, with the summary.)")


async def reply_on_leaving(body: str, session_id: Optional[str], home_of_chat: Any) -> str:
    """The reply of `/new`: *body*, and for a profile whose chats can be placed (``host_pin.switched_on`` of
    *home_of_chat*()) what ``with_owed_on_leaving`` adds. Off, it is *body* at once: nothing is read and no
    thread is waited for. Whatever fails here, the reset's reply is *body*."""
    try:
        home = home_of_chat()
        if not host_pin.switched_on(home):
            return body
        return await asyncio.to_thread(with_owed_on_leaving, body, session_id, home)
    except Exception:   # health: allow BLE001 -- the reset is done; its reply is not held for a line
        logger.exception("fabric: what session %s is owed could not be added to the reply of its reset", session_id)
        return body


def with_owed_on_leaving(body: str, session_id: Optional[str], home: Any = None) -> str:
    """*body*, the reply of `/new`, with the line the conversation it ends is still owed. *home*: the home of the
    profile that conversation is of (a button's callback runs with the bot's profile bound, which can be
    another); the bound one without it. Blocking."""
    from hermes_constants import get_hermes_home
    home = home or get_hermes_home()
    parts = [body, owed_on_leaving(home, session_id), unsent_on_leaving(home, session_id)]
    return "\n\n".join(part for part in parts if part)


def unsent_on_leaving(home: Any, session_id: Optional[str]) -> str:
    """The line for the messages of the conversation `/new` ends that still wait to be sent to its pool computer
    (a gateway was killed while they waited, and the turn its restart resumes did not run); "" for none. They wait
    no more: the conversation is over, and its user is told here to send them again. One that was sent and waits
    for its row is none of them. Blocking."""
    if not session_id:
        return ""
    try:
        with _waiting_lock:     # read and removed as one: a message whose send returns in between is kept
            held = waiting(Path(home), session_id)
            left = [entry for entry in held if not entry.get("sent")]
            if not left:
                return ""
            _rewrite(Path(home), session_id, [entry for entry in held if entry.get("sent")])
    except OSError:     # the file cannot be read or removed: the reset is not held for its line
        logger.warning("fabric: the unsent messages of session %s could not be read at its reset", session_id,
                       exc_info=True)
        return ""
    count = "One message" if len(left) == 1 else f"{len(left)} messages"
    return (f"({count} of the conversation that just ended had not reached its pool computer when the gateway "
            f"restarted, and {'was' if len(left) == 1 else 'were'} never answered. Send {'it' if len(left) == 1 else 'them'} "
            "again here if you still want an answer.)")


def owed_on_leaving(home: Any, session_id: Optional[str]) -> str:
    """The line the conversation `/new` ends is still owed, for the reply of `/new`; "" for nothing, and for a
    profile that never placed a chat. No reply of that conversation follows to carry it. It stays owed, as it is
    not known here that the reply is delivered: `/resume` of the conversation says it again. Blocking."""
    unlooked: list[str] = []
    try:
        if not session_id or not host_pin.placed_once(home):
            return ""
        from fabric.session import stub
        try:
            try:    # no turn of the conversation follows that would
                host_pin.look_late(home, session_id, host_pin.LOOK_WAIT_S)
            except BlockingIOError:     # read before the ledger: a look made in between is said twice, not never
                unlooked = host_pin.unlooked(home, session_id)
        except OSError:     # they stay due; what the ledger holds already is said all the same
            logger.warning("fabric: what session %s is owed of an observed message was not noted at its reset",
                           session_id, exc_info=True)
        owed = [*stub.all_owed(home, session_id), *(stub.Owed("", stub.UNSEEN + host) for host in unlooked)]
        return owed_text(owed).replace("this chat", "the conversation that just ended")
    except OSError:     # a file of the hand-over that cannot be opened: the reset is not held for its line
        logger.warning("fabric: what session %s is owed could not be read at its reset", session_id, exc_info=True)
        return ""


#: How long the reply of a turn that ran waits for the line the chat is owed: the read of what is owed, the
#: line's own send and its acknowledgement (which waits for ``host_pin.mirror_lock``) together. After it the reply
#: goes out, what was begun goes on by itself, and a line that was not acknowledged stays owed.
OWED_WAIT_S = 2.0
_notices: set = set()       # the tasks of ``_within``, kept from the collector until they are done


async def _within(deadline: float, work: Any, session_id: str) -> Any:
    """*work*'s result, or None when it is not done at *deadline* (the loop's clock): it is not cancelled, so a
    send that reaches the chat late is still acknowledged. *work* raises nothing."""
    task = asyncio.ensure_future(work)
    _notices.add(task)
    task.add_done_callback(_notices.discard)
    done, _ = await asyncio.wait({task}, timeout=max(0.0, deadline - asyncio.get_running_loop().time()))
    if done:
        return task.result()
    logger.warning("fabric: the reply of session %s does not wait longer for the line the chat is owed", session_id)
    return None


async def _read_owed(home: Any, session_id: str, host: str) -> list:
    from fabric.session import stub
    try:
        return await asyncio.to_thread(stub.to_say, home, session_id, host)
    except Exception as error:      # whatever the files hold (a byte that is no text, a value of another shape)
        logger.exception("fabric: what session %s is owed could not be read", session_id)
        _page_notes(home, "read", error)
        return []


async def _acknowledge(home: Any, session_id: str, owed: list) -> None:
    from fabric.session import stub
    try:
        await asyncio.to_thread(stub.said, home, session_id, owed)
    except Exception as error:      # the owner has the line; it is said again rather than the reply withheld
        logger.exception("fabric: what session %s is owed could not be recorded as said", session_id)
        _page_notes(home, "recorded as said", error)


async def _send_owed(runner: Any, adapter: Any, source: Any, home: Any, session_id: str, owed: list, host: str) -> None:
    from gateway.run import _interim_metadata
    try:
        sent = await adapter.send(source.chat_id, owed_text(owed, host),
                                  metadata=_interim_metadata(runner._thread_metadata_for_source(source)))
    except Exception:   # whatever the adapter raised: the line stays owed, and the turn's reply still goes out
        logger.warning("fabric: the line owed to session %s was not sent", session_id, exc_info=True)
        return
    if getattr(sent, "success", False):
        await _acknowledge(home, session_id, owed)
    else:
        logger.warning("fabric: the line owed to session %s was not delivered: %s", session_id,
                       getattr(sent, "error", None))


async def _say_owed(runner: Any, source: Any, home: Any, session_id: str, still_current: Any, host: str = "", *,
                    with_reply: bool = False) -> str:
    """Tell the chat what it is owed, and only when a person can read it is it owed no more: what was told is
    acknowledged by its ids. The answer is text to put before the turn's reply, "" for none.

    An adapter whose send shows the text gets the line in a message of its own, acknowledged when that send
    succeeded. One whose send shows nobody the text (``send_shows_text = False``: only a turn's reply is shown)
    gets it in the reply of a turn that ran on a pool computer (*with_reply*), which counts as shown. A turn that
    was stopped or superseded says nothing, and neither does a chat with no adapter, one whose route shows nobody
    anything (``shows_nobody``), or a turn that runs in the gateway on an adapter that shows only replies: the
    line stays for the next reply.

    Nothing here replaces the turn's reply or holds it longer than ``OWED_WAIT_S``: the hand-over's files were
    read before the turn ran (``SessionHosts.run``), and whatever fails now is logged and paged, with the line
    still owed."""
    deadline = asyncio.get_running_loop().time() + OWED_WAIT_S
    owed = await _within(deadline, _read_owed(home, session_id, host), session_id)
    adapter = runner._delivery_adapter_for(source) if owed and still_current() else None
    if adapter is None:
        return ""
    nobody = getattr(adapter, "shows_nobody", None)
    if callable(nobody) and nobody(source.chat_id) is True:
        return ""
    if getattr(adapter, "send_shows_text", True):
        await _within(deadline, _send_owed(runner, adapter, source, home, session_id, owed, host), session_id)
        return ""
    if not with_reply:
        return ""
    await _within(deadline, _acknowledge(home, session_id, owed), session_id)
    return owed_text(owed, host)


def _shows(runner: Any, source: Any, still_current: Any) -> Any:
    """``SessionHosts.run``'s *show*: one line to the chat while its turn waits, in a message of its own. An adapter
    that shows only a turn's reply, a chat nobody reads and a run that is no longer current are shown nothing."""
    async def show(line: str) -> None:
        from gateway.run import _interim_metadata
        adapter = runner._delivery_adapter_for(source) if still_current() else None
        nobody = getattr(adapter, "shows_nobody", None)
        if adapter is None or not getattr(adapter, "send_shows_text", True) or (
                callable(nobody) and nobody(source.chat_id) is True):
            return
        await adapter.send(source.chat_id, line, metadata=_interim_metadata(runner._thread_metadata_for_source(source)))
    return show


def _page_notes(home: Any, what: str, error: Exception) -> None:
    from gateway.turn_error_pager import page_owed_bookkeeping
    from hermes_constants import profile_name_for_home
    page_owed_bookkeeping(profile_name_for_home(home) or "default",
                          f"what a chat is owed could not be {what}: {getattr(error, 'strerror', None) or error}")


def _refused(runner: Any, line: str) -> dict[str, Any]:
    """A turn refused before anything ran: the chat gets *line*, and the admission is recorded as failed, not as a
    completed turn whose output is the refusal."""
    from gateway.session_results import record_unexecuted_failure
    return runner._proxy_error_result(record_unexecuted_failure(line))


def _verdict(result: Any) -> dict[str, Any]:
    """What the far agent said of how its turn ended, for the gateway's writer: it decides by these whether the
    turn's message stays in the record."""
    return {name: result[name] for name in ("failed", "completed", "error", "failure_reason", "compression_exhausted",
                                            "context_overflow") if result.get(name) is not None}


def _placed_result(runner: Any, result: Any, reply: str, row: dict, session_id: str, recorded: dict) -> dict[str, Any]:
    """The gateway's result of a turn a pool computer ran; *reply*: its reply with any owed line before it."""
    if result.get("already_ran"):
        # Sent before (by a gateway that was killed before it wrote so, or delivered twice): not run twice.
        # ``already_ran`` keeps the failed turn's "send it again" off this reply (``run_turn``).
        return {**runner._proxy_error_result(
            f"This message had reached {result['host']} before, and its turn began there: it was not run a second "
            "time. Tools may already have run, and the turn may not have finished. Ask what was done before you "
            "ask for it again."),
            "failed": True, "completed": False, "error": "already ran", "already_ran": True, **recorded}
    if not reply and result.get("stopped"):
        # The lease ended the turn, not the user: said, and never recorded as an empty answer.
        return {**runner._proxy_error_result(
            f"The turn on {result['host']} was stopped before it answered: {result['stopped']}. Tools may already "
            "have run: ask what was done before you ask for it again. `/host` shows where this chat runs."),
            "failed": True, "completed": False, "error": f"stopped: {result['stopped']}", **recorded}
    if not reply and result.get("interrupted"):     # the user's stop: nothing to say, and no empty reply to record
        return {"final_response": "", "messages": [], "api_calls": result.get("api_calls") or 0, "tools": [],
                "interrupted": True, **recorded}
    if not reply:
        logger.warning("fabric turn on %s gave no reply: %s", result["host"], result.get("error") or result.get("frame"))
        why = f" ({result['error']})" if result.get("error") else ""
        return {**runner._proxy_error_result(
            f"The turn on {result['host']} gave no reply{why}. Tools may already have run there. `/host` shows where "
            "this chat runs."),
            **_verdict(result), "failed": True, "completed": False, "error": result.get("error") or "no reply", **recorded}
    # The conversation's rows are on the host and in the central copy; these two are this gateway's own record. What
    # the far agent said of the turn (failed, not completed) stays with it: a failure's text is not a normal answer,
    # and a turn the provider refused is taken out of what the model is sent again (the writer reads
    # ``input_owners``). The first of the two was written when the turn was sent (``sent``), so only the reply is new.
    return {"final_response": reply, "messages": [row, {"role": "assistant", "content": reply}],
            "api_calls": result.get("api_calls") or 0, "tools": [], "agent_persisted": False, **recorded,
            "history_offset": int(recorded["user_row_written"]),
            "session_id": session_id, "response_previewed": False, "interrupted": bool(result.get("interrupted")),
            **_verdict(result)}


def _write_held(store: Any, home: Any, session_id: str, held: list, sent: bool = False) -> None:
    """The messages *held* are given to the gateway's record, each once (by its mark: also a row from before a kill
    that came between the row and the release below, and one the end of its turn took out of the conversation). A
    message waits no more once the store says its row is there, and only then: one that only reached the store's
    retry queue keeps waiting, as that queue ends with this process, and when a write raises, it and the ones
    after it do. *sent*: a pool computer has them, so they wait for their rows only. Blocking, and one call on one
    thread: a stop of the turn that waits for it does not end it half-way."""
    rows = set()
    try:
        for entry in held:
            if store.append_input_once(session_id, entry["row"]):
                rows.add(entry["owner"])
    finally:
        try:
            if rows:
                release(home, session_id, rows)
            if sent and len(rows) < len(held):
                _keep_sent(home, session_id, [entry for entry in held if entry["owner"] not in rows])
        except OSError:     # the file's fault is its own
            logger.exception("fabric session %s: its sent messages could not be updated in %s", session_id, WAITING_DIR)


def _write_late(store: Any, home: Path, session_id: str) -> int:
    """The messages that were sent and wait for their rows get them, if the store can write now. The answer is how
    many messages the transcript has more by it: they are of this chat's turns, not of something else. Blocking."""
    try:
        late = [entry for entry in waiting(home, session_id) if entry.get("sent")]
        if not late:
            return 0
        before = _spoken(store.load_transcript(session_id))
        _write_held(store, home, session_id, late, True)
        return _spoken(store.load_transcript(session_id)) - before
    except Exception:   # health: allow BLE001 -- they wait on, and no turn is refused or unanswered for it
        logger.exception("fabric session %s: its sent messages are not in the gateway's record yet", session_id)
        return 0


def _not_sent_yet(store: Any, home: Any, session_id: str, held: list, own: Optional[str]) -> list:
    """*held* without the messages whose mark the gateway's record holds; those wait no more. Nor with one that was
    sent and waits for its row (``_write_late``). The turn's own message (mark *own*) stays: it is delivered now,
    and the computer is told its id whatever this record holds, as only the computer knows whether it ran (a turn
    with no id runs there unasked). Blocking."""
    from gateway.session_transcript import TranscriptReadError
    held = [entry for entry in held if entry["owner"] == own or not entry.get("sent")]
    try:
        sent = [entry for entry in held
                if entry["owner"] != own and store.has_input_owner(session_id, entry["owner"], taken_back=True)]
    except TranscriptReadError:     # not known: sent again rather than lost
        return held
    if sent:
        try:
            release(home, session_id, {entry["owner"] for entry in sent})
        except OSError:
            logger.exception("fabric session %s: its sent messages still wait in %s", session_id, WAITING_DIR)
    return [entry for entry in held if entry not in sent]


async def _on_pinned_host(runner: Any, *, message: Any, context_prompt: str, channel_prompt: Optional[str], source: Any,
                          session_id: str, session_key: Optional[str], run_generation: Optional[int],
                          history: list, inbound_message_id: Optional[str] = None,
                          persist: Optional[dict] = None) -> Optional[dict[str, Any]]:
    from gateway.run import _load_gateway_config
    from hermes_constants import get_hermes_home, profile_name_for_home
    config, home = _load_gateway_config(), get_hermes_home()
    store = getattr(runner, "session_store", None)
    on = host_pin.sessions_mode(config) == host_pin.FABRIC
    if not session_key or store is None:
        return None
    try:
        # Off, a profile that placed a chat once still tells ``run`` of the turn: it runs here, in no copy.
        if not (on or host_pin.placed_once(home)):
            return None
    except OSError as error:
        # Whether a pool computer may be in a turn of this chat cannot be read: never "it was never placed".
        logger.error("fabric: %s cannot be looked at: %s", home / host_pin.PLACED_FILE, error)
        return _refused(runner, PLACED_UNKNOWN)
    from fabric.session.stub import HostUnavailable, NotesUnreadable
    from gateway.config import platform_value
    from gateway.run_config_loaders import ephemeral_prompt_for_turn
    # The holder gives a chat to one session. A forum topic and each user of a group are sessions of their own in
    # one chat id, so the session key is the chat's scope here.
    chat = {"scope_id": session_key, "chat_id": str(source.chat_id)} if source.chat_id else None
    still_current = runner._run_still_current_fn(session_key, run_generation)
    spoken_then = _spoken(history)
    hosts, has_history = session_hosts(runner), spoken_then > 0

    def grew() -> bool:
        """The gateway's transcript of the chat holds more messages than when this turn read it: something that
        is no turn wrote into it since."""
        return _spoken(store.load_transcript(session_id)) > spoken_then

    # A message with no text is the turn a restart resumes: its message is the transcript's last row already,
    # or it waits on disk (``held``) when the gateway was killed before it was sent.
    held: list[dict] = []
    own = None
    recorded: dict[str, Any] = {"user_row_written": not message}

    def sent() -> None:
        """The turn is out. The computer may hold the message from now on and answer it with a later one, so it
        is in this gateway's record now, as the message of a turn that runs here is from that turn's start: a
        gateway that is stopped or killed before the turn ends would have no row of it, and the chat would be
        without it once it runs here again. On the thread that sent it: a stop of the turn does not end it."""
        if not held:
            return
        if own is not None:     # before the write: also where it fails, a later writer of this row marks it
            _stamp_event(own["owner"])
        try:
            _write_held(store, home, session_id, held, True)
        except Exception:   # health: allow BLE001 -- the turn is out; its end writes the row, as before
            # It waits on until a row with its mark is seen: a stop may have ended the turn, and then no end of it
            # writes the row, and this process can end before the turn's end has written it.
            logger.exception("fabric session %s: its message is not in the gateway's record yet", session_id)
            return
        recorded.update(user_row_written=True, input_owners=[entry["owner"] for entry in held],
                        input_session_id=session_id)
        _stamp_event(held[-1]["owner"])

    def end_of_rows() -> None:
        """The turn has ended: a row that could not be given to the store at the send is given to it now, and one
        in the store's retry queue is written if it can be."""
        if not recorded["user_row_written"]:
            sent()
        _write_late(store, home, session_id)

    async def refused_own(runs_here: bool = False) -> None:
        """This turn's message was not sent and the chat is told so: it waits no more. *runs_here*: nor does one
        that was sent before, as the turn that runs here writes its row."""
        if own is not None:
            await asyncio.to_thread(release, home, session_id, {own["owner"]}, not runs_here)
    try:
        pinned = on and await asyncio.to_thread(lambda: host_pin.resolve(store, session_key, config).host)
        if pinned:      # before any refusal: a message that is refused before it ran is not history
            has_history = await asyncio.to_thread(hosts.gateway_only, home, session_id, has_history, grew)
        if pinned and _refusal(config):
            return _refused(runner, _refusal(config))
        if pinned and _has_model_choice(runner, session_key, source):
            return _refused(
                runner, "This chat has a model of its own (a `/model` choice or its channel's override), and a chat on a pool "
                "computer runs the profile's model. Nothing ran. Clear the model choice, or `/host clear` to run here.")
        if pinned:
            # On disk before the wait for the computer, which can take minutes: a gateway killed in it has the
            # message nowhere else. With it go the ones an earlier kill left unsent, in one turn, as waiting
            # messages are joined for a turn that runs here.
            own = await inbound_record.off_loop_if_long(message, None, None, _entry, session_id, message, inbound_message_id, persist,
                                                        _revision(inbound_message_id))
            message = own["message"] if own is not None else message
            try:
                held[:] = await asyncio.to_thread(hold, home, session_id, own)
            except (OSError, TypeError, ValueError):
                logger.exception("fabric session %s: its message is not kept while it waits for %s", session_id, pinned)
                held[:] = [own] if own is not None else []
            if len(held) > (own is not None):
                # A message an earlier kill left waiting whose row the record already has was sent before that
                # kill (the row is written when the turn is out): the computer has it, and it is not sent twice.
                # One that was sent and has no row yet gets it here, before this turn's.
                spoken_then += await asyncio.to_thread(_write_late, store, home, session_id)
                held[:] = await asyncio.to_thread(_not_sent_yet, store, home, session_id, held,
                                                  own["owner"] if own is not None else None)
            recorded["user_row_written"] = not held
        result = await hosts.run(
            config, store, session_key, home=home, profile=profile_name_for_home(home) or "default",
            session_id=session_id, message="\n\n".join(entry["message"] for entry in held) if held else message,
            context_prompt=ephemeral_prompt_for_turn(runner, source, context_prompt, channel_prompt) if pinned else "",
            platform=platform_value(getattr(source.platform, "value", source.platform)), chat=chat,
            token=await asyncio.to_thread(coordinator_token, config) if pinned else "",     # only a placed turn asks
            cancelled=lambda: not still_current(), has_history=has_history,
            pin=pinned or "", grew=grew,    # the pin the checks above saw: one set since waits for the next turn
            show=_shows(runner, source, still_current), on_sent=sent,
            # By the mark each message waits under, which a restart reads back from disk: the computer runs a
            # message once, whatever this gateway knows of an earlier send (it was killed before it wrote).
            deliveries=[_delivery(entry) for entry in held])
        if result is None:      # it runs here: what the chat is owed goes out before its reply
            await refused_own(runs_here=True)
            # A message an earlier kill left unsent is a row of the record this chat now runs on.
            left = await asyncio.to_thread(waiting, home, session_id)
            if left:
                await asyncio.to_thread(_write_held, store, home, session_id, left)
                # The turn that runs here now read its history before these rows were there: it reads again.
                if isinstance(history, list):
                    history[:] = await asyncio.to_thread(store.load_transcript, session_id)
            await _say_owed(runner, source, home, session_id, still_current)
            return None
        await asyncio.to_thread(end_of_rows)
        if result.get("left_out") and recorded.get("input_owners"):
            # A message the computer left out was run by an earlier turn: this turn's verdict (a refusal
            # takes its input out of the record) is not of it.
            recorded["input_owners"] = [entry["owner"] for entry in held
                                        if _delivery(entry)["id"] not in result["left_out"]]
    except (host_pin.PinnedHostUnavailable, host_pin.PinAskRefused, HostUnavailable, NotesUnreadable) as unavailable:
        await refused_own()
        return _refused(runner, str(unavailable))
    except host_pin.PinWaitCancelled:
        await refused_own()
        return {"final_response": "", "messages": [], "api_calls": 0, "tools": [], "interrupted": True, **recorded}
    except asyncio.CancelledError:
        # The user's /stop or /new ends the wait this way (the run is no longer current): the message they
        # stopped is not kept for a later turn. A gateway that stops keeps it: its restart sends it.
        if own is not None and not still_current() and not getattr(runner, "_draining", False):
            await asyncio.shield(refused_own())     # a second stop does not end it
        raise
    reply = result["final_response"]
    if reply:
        # In a message of its own, before the reply: its send result says whether the owner has the line, and only
        # then is it owed no more. A reply the gateway discards (the run is no longer current) says nothing. In
        # the reply itself where the chat's adapter shows nothing else.
        line = await _say_owed(runner, source, home, session_id, still_current, host=result["host"], with_reply=True)
        if line:
            reply = f"{line}\n\n{reply}"
    # A row the store has not taken is the turn's end to write: the same row, so its mark is found by what waits.
    row = {"role": "user", "content": message} if own is None or recorded["user_row_written"] else own["row"]
    return _placed_result(runner, result, reply, row, session_id, recorded)


def _spoken(history: Any) -> int:
    return sum(row.get("role") in ("user", "assistant") for row in history or ())


def spoken(history: Any) -> bool:
    """Whether the gateway's transcript of a chat holds a message of the user or the model."""
    return _spoken(history) > 0


async def run_off_host(runner: Any, *, history: list, event_message_id: Optional[str], scheduled_heartbeat: bool,
                       channel_prompt: Optional[str] = None, inbound_message_id: Optional[str] = None,
                       persist: Optional[dict] = None, **turn: Any) -> Optional[dict[str, Any]]:
    """The turn's result when it ran on the pinned pool host or through the proxy; None when it runs here.
    *persist*: what a turn that runs here writes its message's row with (``message``, ``timestamp``,
    ``display_kind``, ``display_metadata``), and what names it (``_entry``): ``words``, what its sender wrote, and
    ``delivery_id``, the adapter's name of a message that has no message id."""
    placed = await _on_pinned_host(runner, history=history, channel_prompt=channel_prompt,
                                   inbound_message_id=inbound_message_id, persist=persist, **turn)
    if placed is not None or not runner._get_proxy_url():
        return placed
    return await runner._run_agent_via_proxy(history=history, event_message_id=event_message_id,
                                             scheduled_heartbeat=scheduled_heartbeat, **turn)
