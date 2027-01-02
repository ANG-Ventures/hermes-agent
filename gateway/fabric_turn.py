"""Where a gateway turn runs when it does not run in this process.

``run_off_host`` is the one question ``_run_agent_inner`` asks before it builds a local agent: a conversation pinned
to a pool host under ``placement.sessions: fabric`` runs there (``fabric.session.stub``), a gateway with a proxy URL
forwards to it, and anything else answers None and runs here, as today.
"""
from __future__ import annotations

import asyncio
import base64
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
#: was accepted for a pool computer and did not begin there yet. The wait for the computer can take minutes, and a
#: gateway that is killed in it has the message nowhere else: no transcript holds it before it is sent, and nobody
#: runs a row of the transcript. A line leaves the file when its message is a row of the gateway's record and began
#: on the computer (``_LetGo``), or was refused to the user.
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
        # An event that is delivered again while its first delivery still waits is one message, also when it has a file
        # more now: nothing is in the first that is not in this one. It keeps its place, and its files are those of
        # now: the first delivery's can be gone from the cache.
        before = waiting(home, session_id)
        path = _waiting_file(home, session_id)
        again = [kept for kept in before if _part_ids(kept) <= _part_ids(entry)] if entry is not None else []
        if entry is not None:   # where it was sent before stays known: its row is there, and it may not have begun
            entry = {**entry, **{name: kept[name] for kept in again if kept["owner"] == entry["owner"]
                                 for name in ("to", "at") if name in kept}}
        if entry is not None and again:
            _rewrite(path, [entry if kept is again[0] else kept for kept in before if kept is again[0] or kept not in again])
        elif entry is not None:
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


def _hold_or_go_on(home: Path, session_id: str, own: Optional[dict], host: str) -> list[dict]:
    """``hold``. A turn whose message cannot be kept on disk is sent all the same. Blocking."""
    try:
        return hold(home, session_id, own)
    except (OSError, TypeError, ValueError):
        logger.exception("fabric session %s: its message is not kept while it waits for %s", session_id, host)
        return [own] if own is not None else []


def _sent_now(held: list[dict], out: list[dict], host: str) -> dict[str, str]:
    """Where each part of the messages *held* was sent, now that *host* was sent *out* (``_loaded``). A file that could
    not be sent was not. What was sent to another computer before (``at``) stays so, also when *host* got it again
    beside something new: it was told not to do that part."""
    now = {part["id"]: host for delivery in out for part in delivery.get("parts") or (delivery,) if not part.get("not_given")}
    return {**now, **{name: at for entry in held for name, at in entry.get("at", {}).items() if at != host}}


def _note_sent(home: Path, session_id: str, held: list[dict], sent: dict[str, str], host: str) -> None:
    """The entries *held* were sent to *host*: each says so on disk (``to``), whichever computer it was queued for or
    sent to before, and where each of its parts was (``at``, of *sent*: ``_sent_now``). By that a later turn knows what
    of them it must not send to another computer (``_not_sent_elsewhere``). Blocking."""
    owners = {entry["owner"] for entry in held}
    with _waiting_lock:
        before = waiting(home, session_id)
        after = [{**entry, "to": host, "at": {name: sent[name] for name in sorted(_part_ids(entry)) if name in sent}}
                 if entry["owner"] in owners else entry for entry in before]
        if after != before:
            _rewrite(_waiting_file(home, session_id), after)


#: In the profile home: a file per session (named as its markers), one JSON object: the name of each part of a message
#: (``_parts``) that was sent to a pool computer -> that computer, of the last send; the newest ``WHERE_KEPT``. It is
#: what is left of a message that waits no more: when the platform delivers it again and the chat has moved, only the
#: old computer knows whether it ran.
WHERE_DIR, WHERE_KEPT = "fabric-where", 500


def _where_file(home: Path, session_id: str) -> Path:
    return home / WHERE_DIR / _waiting_file(home, session_id).name


def sent_where(home: Path, session_id: str) -> dict[str, str]:
    """What ``WHERE_DIR`` has of the session. A file that cannot be read says nothing, and holds no turn. Blocking."""
    try:
        known = json.loads(_where_file(home, session_id).read_text(encoding="utf-8-sig"))
        if isinstance(known, dict):
            return known
        logger.warning("fabric session %s: what says where its messages were sent is no record", session_id)
    except FileNotFoundError:
        pass
    except (OSError, ValueError) as error:
        logger.warning("fabric session %s: where its messages were sent cannot be read: %s", session_id, error)
    return {}


def _sent_to(home: Path, session_id: str, entries: list[dict]) -> dict[str, str]:
    """Where the parts of messages were sent: ``WHERE_DIR``, and the waiting lines of *entries* (``_note_sent``; one of
    before ``at`` was sent whole), which say it also when that file could not be written. Blocking."""
    lines = [entry.get("at", dict.fromkeys(_part_ids(entry), entry["to"])) for entry in entries if entry.get("to")]
    return {**{name: at for line in lines for name, at in line.items()}, **sent_where(home, session_id)}


def _note_where(home: Path, session_id: str, names: dict[str, str]) -> None:
    """*names* (``_sent_now``) were sent. Blocking. Raises nothing: the turn is out, and its rows are still to be
    written."""
    path = _where_file(home, session_id)
    try:
        with _waiting_lock:
            path.parent.mkdir(mode=0o700, exist_ok=True)
            before = {name: at for name, at in sent_where(home, session_id).items() if name not in names}
            _rewrite(path, [dict([*before.items(), *names.items()][-WHERE_KEPT:])])
    except OSError:
        logger.exception("fabric session %s: where its messages were sent is not noted", session_id)


def release(home: Path, session_id: str, owners: Any) -> None:
    """The entries *owners* wait no more: sent, or refused to the user."""
    with _waiting_lock:
        left = [entry for entry in waiting(home, session_id) if entry["owner"] not in owners]
        path = _waiting_file(home, session_id)
        if not left:
            path.unlink(missing_ok=True)
            return
        _rewrite(path, left)


class _LetGo:
    """When the messages of a turn that was sent wait no more: their rows are written and the computer said that they
    began there, whichever comes last. A gateway killed between the two sends them again, and the computer leaves out
    what it began. Both are told from threads of their own. A turn that came back with any result lets its messages go
    too, on purpose also when the computer never said that they began (it failed, or the lease stopped it, before its
    first model call): the chat is told so, as it is of a turn that fails here, and nothing is sent again unasked."""

    def __init__(self, home: Path, session_id: str) -> None:
        self._home, self._session_id, self._lock = home, session_id, threading.Lock()
        self._rows: set[str] = set()
        self._began = False

    def written(self, owners: set[str]) -> None:
        with self._lock:
            self._rows |= owners
            self._release()

    def began(self) -> None:
        """Also of a turn that ended, whatever became of it: its user was answered, or stopped it."""
        with self._lock:
            self._began = True
            self._release()

    def _release(self) -> None:
        if not (self._began and self._rows):
            return
        try:
            release(self._home, self._session_id, self._rows)
            self._rows = set()
        except (OSError, ValueError):   # the rows are written: the file's fault is its own
            logger.exception("fabric session %s: its sent messages still wait in %s", self._session_id, WAITING_DIR)


def _rewrite(path: Path, entries: list[dict]) -> None:
    fresh = path.with_name(path.name + ".new")
    with fresh.open("w", encoding="utf-8") as file:
        file.write("".join(json.dumps(entry) + "\n" for entry in entries))
        file.flush()
        os.fsync(file.fileno())     # it is the only copy of what waits
    os.replace(fresh, path)


#: The most bytes of files one turn sends a pool computer: they travel in the turn's one line.
MEDIA_MAX_BYTES = 64 * 1024 * 1024


def _take_media(runner: Any, session_key: str) -> list[dict]:
    """The pictures and clips the turn's preparation kept for the model itself (native mode). The text says nothing
    of them. Taken, as the turn that runs here takes them: a later turn must not find them."""
    from gateway.run_inbound_native_media import consume_native_media
    images = runner._consume_pending_native_image_paths(session_key)
    clips = consume_native_media(runner, session_key)
    return [*({"kind": "image", "path": str(path)} for path in images),
            *({"kind": "audio", "path": str(path)} for path in clips.get("audio") or ()),
            *({"kind": "video", "path": str(path), "with_audio": bool(clips.get("video_audio", True))}
              for path in clips.get("video") or ())]


#: What a file's path is in a text the pool computer is sent: letters only, so no mask takes it for a number.
_LETTERS = str.maketrans("0123456789", "ghijklmnop")


def _by_path(text: Any, sent: Any, media: list[dict]) -> list[dict]:
    """The files of *sent* that *text* names by their path and the model is not given itself (*media*): a document, a
    clip or picture kept as a file. Each with what ``stands`` for its path in the text until the pool computer has the
    file (``_standing``). An address is no file: it is as good there as here."""
    given = {item["path"] for item in media}
    paths = dict.fromkeys(str(path) for one in sent for path in one.files)
    return [{"kind": "file", "path": path, "stands": "file-" + uuid.uuid4().hex.translate(_LETTERS)} for path in paths
            if isinstance(text, str) and os.path.isabs(path) and path not in given and path in text]


def _standing(text: Any, files: list[dict]) -> Any:
    for item in sorted(files, key=lambda item: len(item["path"]), reverse=True):   # one path can begin with another
        text = text.replace(item["path"], item["stands"])
    return text


def _put_back(runner: Any, session_key: str, media: list[dict]) -> None:
    """The turn runs here after all (its pin was taken off while it was prepared): its agent looks for them there."""
    if not media:
        return

    def of(kind: str) -> list[str]:
        return [item["path"] for item in media if item["kind"] == kind]
    state = runner._session_state(session_key).persistent
    state.native_image_paths = of("image")
    if of("audio") or of("video"):
        state.native_media = {"audio": of("audio"), "video": of("video"),
                              "video_audio": all(item.get("with_audio", True) for item in media)}


def _digest(named: str) -> str:
    return "placed-" + hashlib.sha256(named.encode()).hexdigest()[:32]


def _parts(session_id: str, one: inbound_record.Sent, what: str = "its text", around: Any = "") -> list[dict]:
    """The names of what one platform message brought: its text, and each file the turn has of it, with the words the
    model is told them by. The pool computer runs a turn when one of its names is new there, so a message that comes
    again with a file it lacked runs, and one that comes again in another company does not.

    A name holds the platform's id of the message where it has one, else what its adapter names the delivery by
    (``delivery_id``: Signal and SimpleX): the platform delivers a message again when the gateway died before it
    answered, and that is the same message, not a second one. An edit is a message of its own, by the platform's name
    of the edit, and by its words (what the sender wrote, before anything is put before or into it) for a platform
    that sends an edit under the message's id and names no revision. Where the adapter names every version of a
    message (Slack: both ids), the words are left out: the same version can come with a link preview in its text.
    Never the text the model is sent: that holds what an ``@file:`` reference read, a skill loaded for a new session,
    a picture's description, and the same message delivered again can get another. A file is named by what is in it:
    its path is another at each delivery. One that cannot be read is not named, as the turn does not have it.
    *what* tells the model which text it is and quotes none of it: a CVC is known as one only beside its card, which
    can be in another message. *around*: the turn's text, by which a file's name is masked. Blocking."""
    named = (f"{session_id}\n{one.message_id or ''}\n{one.revision or ''}\n{one.delivery_id or ''}"
             if one.message_id or one.delivery_id else uuid.uuid4().hex)
    words, files = inbound_record.words_to_name(one.words or ""), []
    for path in one.files:
        try:
            with open(path, "rb") as file:
                held = hashlib.file_digest(file, "sha256").hexdigest()
        except OSError:
            continue
        files.append({"id": _digest(f"{named}\nfile {held}"), "path": str(path),
                      "what": inbound_record.row_content(f"the file {Path(path).name}", turn=around)})
    if files and not words:
        return files
    version = "" if one.message_id and one.delivery_id else words
    return [{"id": _digest(f"{named}\ntext {version}"), "what": what}, *files]


#: How each adapter begins the text of a file it puts into a message, before the caption.
_FILE_TEXT = "[Content of "


def _said_at(text: str, words: list[str]) -> Optional[list[int]]:
    """Where each of the *words*, in their order, stands in *text*: at its end, one after the other. A file's text can hold
    the same words, so beside one each has to be found once. None when that cannot be told."""
    for between in ("\n", "\n\n") if _FILE_TEXT not in text else ():
        if text.endswith(joined := between.join(words)):
            at = len(text) - len(joined)
            return [at + len(between.join([*words[:number], ""])) for number in range(len(words))]
    places = [text.find(one) for one in words]
    ends = [place + len(one) for place, one in zip(places, words)]
    once = all(text.count(one) == 1 and text[end:end + 1] in ("", "\n") for one, end in zip(words, ends))
    return places if once and all(end < place for end, place in zip(ends, places[1:])) else None


def _notes_apart(text: str, marks: dict[str, int], count: int) -> Optional[tuple[list[list[str]], str]]:
    """The notes the preparation put before the words, by the message (of *count*) whose file each names, and the text
    after them. *marks*: what names a file in *text* -> its message. A note ends with the paragraph that names its file;
    what stands before it (a picture's description, a quote) goes with it. None when a paragraph names files of two."""
    notes: list[list[str]] = [[] for _ in range(count)]
    at, last = 0, None
    for place, owner in sorted((text.find(mark), owner) for mark, owner in marks.items()):
        if place < 0 or (place < at and owner != last):
            return None
        if place >= at:
            end = text.find("\n\n", place)
            end = len(text) if end < 0 else end
            notes[owner].append(text[at:end])
            at, last = end + 2, owner
    return notes, text[at:]


def _apart(text: str, words: list[str], marks: dict[str, int], files: set[int]) -> Optional[list[str]]:
    """*text* cut into the text of each of the joined messages it is made of; None when it cannot be told whose a piece
    is. *words*: what the sender of each wrote, "" only for one of those with *files*. *marks*: ``_notes_apart``. What
    stands before the words (who writes, the channel's backlog) goes with the first of them; a file's text, with the one
    message there that has a note of a file. An album has a caption that two items share once: it is of both."""
    if not all(one or number in files for number, one in enumerate(words)) or (
            found := _notes_apart(text, marks, len(words))) is None:
        return None
    cut, rest = found
    noted = {number for number, its in enumerate(cut) if its}
    first = {one: number for number, one in reversed(list(enumerate(words))) if one}
    for spoken in ([number for number, one in enumerate(words) if one], sorted(first.values())):
        if (places := _said_at(rest, [words[number] for number in spoken]) if spoken else []) is not None:
            break
    else:
        return None
    at, before = 0, -1
    for number, place in zip([*spoken, len(words)], [*places, len(rest)]):
        gap, its = rest[at:place], words[number] if number < len(words) else ""
        if at == 0 and _FILE_TEXT not in gap:
            cut[number if its else 0].append(gap + its)
        else:
            if gap.strip():
                of = [one for one in noted if before < one <= number]
                if len(of) != 1 or not (at == 0 or gap.lstrip().startswith(_FILE_TEXT)):
                    return None
                cut[of[0]].append(gap.strip("\n"))
            if its:
                cut[number].append(its)
        at, before = place + len(its), number
    for number, one in enumerate(words):
        if one and number not in spoken:
            cut[number].append(one)
    return ["\n\n".join(filter(None, its)) for its in cut]


def _files_apart(text: str, words: list[str], sent: Any, media: list[dict]) -> Optional[list[tuple[str, list[dict]]]]:
    """The text (``_apart``) and the *media* of each of the joined messages *sent*. *text* names a file by what
    ``stands`` for it. None when a file is of no message or of two, or the model is told nothing of one."""
    owner = {str(path): number for number, one in enumerate(sent) for path in one.files}
    given = {item["path"]: item.get("stands") for item in media}
    if len(owner) != sum(len(one.files) for one in sent) or not given.keys() <= owner.keys():
        return None
    marks = {given.get(path) or path: number for path, number in owner.items() if given.get(path, "file")}
    texts = _apart(text, words, marks, set(owner.values()))
    if texts is None or any((mark in one) != (number == of) for mark, of in marks.items() for number, one in enumerate(texts)):
        return None
    return [(one, [item for item in media if owner[item["path"]] == number]) for number, one in enumerate(texts)]


def _shown_media(text: str, media: list[dict]) -> str:
    """The text of the record's row for a message with *media*: for pictures as the agent of a turn that runs here
    stores it (``image_routing.build_native_content_parts``), so a chat that runs here again finds them."""
    from agent.image_routing import build_native_content_parts
    from session_rules.turns import _durable_content
    clips = [f"[User sent {'audio' if item['kind'] == 'audio' else 'a video'}: {item['path']}]"
             for item in media if item["kind"] != "image"]
    images = [item["path"] for item in media if item["kind"] == "image"]
    if images:
        text = _durable_content(build_native_content_parts(text, images)[0]) or text
    return "\n\n".join(filter(None, [text, "\n".join(clips)]))


#: In the ``display_metadata`` of a placed message's row: the names of its parts, where it has more than its ``owner``.
ROW_PARTS = "gateway_input_parts"


def _entry(session_id: str, message: Any, inbound_message_id: Optional[str], persist: Optional[dict],
           media: Any = ()) -> Optional[dict]:
    """What is kept of a turn's message while it waits: the row the gateway's record gets when it is sent (the row
    a turn that runs here writes at its start, and the mark, ``owner``, by which every later writer knows it is
    written), and ``deliveries``, what the computer is sent: text, *media* (``_take_media``) and the names of what is
    in them (``_parts`` of *persist*'s ``sent``). Messages that were joined into the turn are a delivery each, with
    its own files, where the text can be cut (``_files_apart``), so one that was sent before is left out; where it cannot,
    they are one delivery with the names of all. A file the text names by its path goes with them (``_by_path``). None for a turn with no message
    of its own. Row and text are masked as the agent of a turn that runs here masks them (the setting of the profile in
    scope: the chat's). Blocking."""
    media = list(media)
    if not message and not media:
        return None
    persist = persist or {}
    shown = message if persist.get("message") is None else persist["message"]
    raw = message
    row_text = _shown_media(shown or "", media) if media else shown     # masked with the files' names in it
    sent = persist.get("sent") or (inbound_record.Sent(inbound_message_id),)
    files = _by_path(message, sent, media)
    told = inbound_record.row_content(_standing(message, files), turn=shown)
    content, message = inbound_record.row_content(row_text, turn=message), inbound_record.row_content(message, turn=shown)
    media += files
    around = inbound_record.said_words(raw, shown)
    parts = [_parts(session_id, one, "its text" if len(sent) == 1 else f"the text of message {number} of {len(sent)}", around)
             for number, one in enumerate(sent, 1)]
    sending = {item["path"] for item in media}     # of no other file is the path kept: its name can hold a number
    parts = [[{name: value for name, value in part.items() if name != "path" or value in sending} for part in its]
             for its in parts]
    apart = None
    if len(sent) > 1:
        apart = _files_apart(told or "", [inbound_record.row_content(one.words or "") for one in sent], sent, media)
    if apart:
        deliveries = [_delivery(text, its, files) for (text, files), its in zip(apart, parts)]
    else:
        deliveries = [_delivery(told or "", [part for its in parts for part in its], media)]
    owner = _delivery("", [part for its in parts for part in its])["id"]
    row = {"role": "user", "content": content,
           "timestamp": persist.get("timestamp") or time.time(),
           "display_metadata": {**(persist.get("display_metadata") or {}), "gateway_input_owner": owner}}
    ids = sorted({part["id"] for its in parts for part in its})
    if ids != [owner]:
        row["display_metadata"][ROW_PARTS] = ids
    if persist.get("display_kind"):
        row["display_kind"] = persist["display_kind"]
    if inbound_message_id:
        row["message_id"] = str(inbound_message_id)
    return {"owner": owner, "message": message or "", "row": row, "deliveries": deliveries}


def _delivery(text: str, parts: list[dict], media: Any = ()) -> dict[str, Any]:
    """One message as the pool computer is told of it. Its id is of its parts, so a restart of this gateway gives it
    the same one."""
    ids = list(dict.fromkeys(part["id"] for part in parts))
    return {"id": ids[0] if len(ids) == 1 else _digest("\n".join(ids)), "message": text, "parts": parts,
            **({"media": list(media)} if media else {})}


def _deliveries(entry: dict) -> list[dict]:
    """*entry*'s ``deliveries`` as they wait on disk."""
    return entry.get("deliveries") or [{"id": entry["owner"], "message": entry["message"]}]


def _part_ids(entry: dict) -> set[str]:
    return {part["id"] for delivery in _deliveries(entry) for part in delivery.get("parts") or (delivery,)}


def _loaded(held: list[dict]) -> list[dict]:
    """The deliveries of *held* as they are sent: each file with its bytes, as the computer has no file of
    this one. What cannot be read, or is too much for one turn, is said in the text, and its part is ``not_given``: the
    file itself has not run, and does when the message comes again and it can be sent. Blocking."""
    left, loaded = MEDIA_MAX_BYTES, []
    for delivery in (delivery for entry in held for delivery in _deliveries(entry)):
        media, lost, kept, text = [], [], set(), delivery["message"]
        names = {part["path"]: part["id"] for part in delivery.get("parts") or () if part.get("path")}
        for item in delivery.get("media") or ():
            path = Path(item["path"])
            try:
                if path.stat().st_size > left:
                    raise OSError("it is too large")
                data = path.read_bytes()
            except OSError as error:
                logger.warning("fabric: the %s of a message is not sent: %s", item["kind"], error.strerror or error)
                lost.append(f"[The {item['kind']} {inbound_record.masked_name(path.name)} that came with this message "
                            f"could not be sent to this computer: {error.strerror or error}.]")
                text = text.replace(item["stands"], "(not on this computer)") if "stands" in item else text
                continue
            kept.add(item["path"])
            left -= len(data)
            media.append({**{name: value for name, value in item.items() if name != "path"},
                          "name": inbound_record.masked_name(path.name), "part": names.get(item["path"]),
                          "data": base64.b64encode(data).decode("ascii")})
        gone = {item["path"] for item in delivery.get("media") or ()} - kept
        parts = [{"id": part["id"], "what": part["what"], **({"not_given": True} if part.get("path") in gone else {})}
                 for part in delivery.get("parts") or ()]
        loaded.append({**delivery, **({"parts": parts} if parts else {}), "message": "\n\n".join(filter(None, [*lost, text])),
                       **({"media": media} if "media" in delivery else {})})
    return loaded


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
    no more: the conversation is over, and its user is told here to send them again. Blocking."""
    if not session_id:
        return ""
    try:
        left = waiting(Path(home), session_id)
        if not left:
            return ""
        release(Path(home), session_id, {entry["owner"] for entry in left})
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


def _placed_result(runner: Any, result: Any, reply: str, message: Any, session_id: str, recorded: dict) -> dict[str, Any]:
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
    return {"final_response": reply, "messages": [{"role": "user", "content": message},
                                                  {"role": "assistant", "content": reply}],
            "api_calls": result.get("api_calls") or 0, "tools": [], "agent_persisted": False, **recorded,
            "history_offset": int(recorded["user_row_written"]),
            "session_id": session_id, "response_previewed": False, "interrupted": bool(result.get("interrupted")),
            **_verdict(result)}


def _write_held(store: Any, session_id: str, held: list, written_now: Any) -> list:
    """The messages *held* are rows of the gateway's record, each once (by its mark); the answer is the entries
    whose row this call wrote. *written_now* is told whose row is there (``_LetGo.written``), and of no other: when a
    write fails, it and the ones after it keep waiting, as the waiting file is their only copy here. Blocking, and one
    call on one thread: a stop of the turn that waits for it does not end it half-way."""
    rows, new = set(), []
    try:
        for entry in held:
            # There already: a row from before a kill that came between the row and the release below, or one the end
            # of its turn took out of the conversation (refused, too long). Delivered again, it stays out.
            if store.append_input(session_id, entry["row"], unless=entry["owner"]):
                new.append(entry)
            rows.add(entry["owner"])
    finally:
        written_now(rows)
    return new


def _told_once(store: Any, session_id: str, wrote: list) -> None:
    """The messages *wrote* did not run now, and their rows were written. A row other rows tell all of (also of what was
    left out of the turn; it was joined with others when it was sent) is taken out of the conversation again: a chat that runs here later would read it as
    asked twice. After its write, as that puts the rows in which wait for the database. Blocking."""
    from gateway.session_transcript import TranscriptReadError
    unsure = {entry["owner"]: set(entry["row"]["display_metadata"].get(ROW_PARTS) or [entry["owner"]]) for entry in wrote}
    if unsure:
        told: set[str] = set()
        try:
            for row in store.load_transcript(session_id, repair_alternation=False):
                mark = row.get("display_metadata") or {}
                if (owner := mark.get("gateway_input_owner")) and owner not in unsure:
                    told.update(mark.get(ROW_PARTS) or [owner])
            store.take_back_inputs(session_id, [owner for owner, ids in unsure.items() if ids <= told])
        except TranscriptReadError:     # it stays twice
            logger.exception("fabric session %s: a message that did not run again is in the record twice", session_id)


def _read_left(store: Any, home: Path, session_id: str, let_go: _LetGo, history: Any) -> None:
    """The chat runs here now: a message an earlier kill left unsent is a row of the record it runs on, and waits no
    more. The turn read its *history* before these rows were there: it reads again. Blocking."""
    left = waiting(home, session_id)
    let_go.began()      # they run nowhere else: their row is all they wait for
    if left and _write_held(store, session_id, left, let_go.written) and isinstance(history, list):
        history[:] = store.load_transcript(session_id)


def _ran_now(store: Any, session_id: str, held: list, wrote: list, left_out: Any) -> list[str]:
    """The owners of *held* the turn ran something of: its verdict (a refusal takes its input out of the record) is not
    of a message the computer left out (*left_out*), which an earlier turn ran. Of those, the rows this turn *wrote*
    are looked at (``_told_once``). Blocking."""
    left = [entry for entry in held if {delivery["id"] for delivery in _deliveries(entry)} <= set(left_out)]
    _told_once(store, session_id, [entry for entry in left if entry in wrote])
    return [entry["owner"] for entry in held if entry not in left]


def _end_writes_row(home: Path, session_id: str, own: Optional[dict], recorded: dict) -> None:
    """The turn has ended. Where the row of its message *own* could not be written when it was sent, the turn's end
    writes it, so the message waits no more. Blocking."""
    if own is None or recorded["user_row_written"]:
        return
    try:
        release(home, session_id, {own["owner"]})
    except OSError:     # the turn is answered: the file's fault is its own
        logger.exception("fabric session %s: its sent message still waits in %s", session_id, WAITING_DIR)


def _not_sent_elsewhere(home: Path, session_id: str, held: list[dict], host: str) -> tuple[list[dict], list[dict], list[dict]]:
    """*held* without what was sent to another computer than *host*, the entries of which a message is left out, and
    what *host* is to be sent (``_loaded``).
    Whether one ran is known on the computer it was sent to (``began``) and nowhere else, so *host* could run it a
    second time, also when the platform delivers it again now. Where one was sent is in files (``_sent_to``) and in no
    database: a look there can fail. One that was sent to *host* stays: it may not have begun there, and is left out if
    it did. Messages that were joined into one turn are looked at one by one; one that has a new part runs, and says
    which part is not (``left_to_run``, as the computer itself does it). A new file that cannot be sent now either, or
    finds no room beside the others, is no reason to send the rest again. Blocking."""
    from fabric.session.deliveries import left_to_run
    elsewhere = {name: at for name, at in _sent_to(home, session_id, held).items() if at != host}
    nothing_new: set[str] = set()
    while True:
        left, gone = [], []
        for entry in held:
            its, known = _deliveries(entry), {name: elsewhere[name] for name in sorted(_part_ids(entry)) if name in elsewhere}
            run = [one for one in left_to_run(its, known)[0] if one["id"] not in nothing_new]
            sent = {one["id"] for one in run}       # one named twice in the turn is in it once, and is not left out
            if any(one["id"] not in sent and _part_ids({"deliveries": [one]}) & known.keys() for one in its):
                gone.append({**entry, "to": next(iter(known.values()))})
            if run:
                left.append({**entry, "deliveries": run, "at": known})
        out = _loaded(left)
        idle = {one["id"] for one in out if _part_ids({"deliveries": [one]}) & elsewhere.keys()
                and _sent_now([], [one], host).keys() <= elsewhere.keys()}
        if not idle:
            return left, gone, out
        nothing_new |= idle


def _tell_dropped(store: Any, home: Path, session_id: str, dropped: list[dict], held: list[dict], host: str) -> None:
    """Of the messages *dropped* something is not sent to *host* (``_not_sent_elsewhere``): the chat is owed a line of
    each. One of which nothing is (it is not in *held*) is a row of the record and waits no more. After the turn was
    sent, as the row can wait for the database: until then they wait on, also when the turn is refused. A kill in here
    does it all again, and owes no line twice. Blocking. Raises nothing: the turn is out."""
    if not dropped:
        return
    from fabric.session import stub
    logger.warning("fabric session %s: %d message(s) that were sent to %s before are not sent to %s: it is not known "
                   "whether they ran", session_id, len(dropped), ", ".join(sorted({entry["to"] for entry in dropped})), host)
    sent = {entry["owner"] for entry in held}
    try:
        for entry in dropped:
            stub._owe(home, session_id, stub.DROPPED + entry["to"], entry["owner"])
        _told_once(store, session_id, _write_held(store, session_id, [entry for entry in dropped if entry["owner"] not in sent],
                                                  lambda owners: release(home, session_id, owners)))
    except Exception:   # health: allow BLE001 -- they wait on, and the next turn tells it
        logger.exception("fabric session %s: what is said of its dropped messages is not done", session_id)


def _sent_before(home: Path, session_id: str, inbound_message_id: Optional[str], persist: Optional[dict]) -> str:
    """The pool computer all of the message of a turn that would run here was sent to before, or "". The gateway cannot
    cut a turn of its own: one that holds something new runs whole. Blocking."""
    known = _sent_to(home, session_id, waiting(home, session_id))
    if not known:       # no file of the message is read for a chat that sent none
        return ""
    sent = (persist or {}).get("sent") or (inbound_record.Sent(inbound_message_id),)
    at = {known.get(part["id"]) for one in sent for part in _parts(session_id, one)}
    return "" if None in at else ", ".join(sorted(filter(None, at)))


def _not_again(runner: Any, store: Any, home: Path, session_id: str, own: Optional[dict], at: str,
               recorded: dict) -> dict[str, Any]:
    """The result of a turn whose message *own* was sent to *at* before and does not run: the chat is told so. Its row
    is in the record once, also when its first one still waits for the database (``append_input``) or tells of other
    messages too (``_told_once``). Nothing is sent after this, so its row may wait for the database here. Blocking."""
    logger.warning("fabric session %s: a message that was sent to %s came again after the chat moved and is not run: "
                   "it is not known whether it ran there", session_id, at)
    recorded["user_row_written"] = False
    if own is not None:
        try:
            if store.append_input(session_id, own["row"], unless=own["owner"]):
                _told_once(store, session_id, [own])
            recorded["user_row_written"] = True
            release(home, session_id, {own["owner"]})
        except Exception:   # health: allow BLE001 -- the turn's end writes it
            logger.exception("fabric session %s: the row of a message that came again is not written yet", session_id)
        _stamp_event(own["owner"])
        _end_writes_row(home, session_id, own, recorded)
    # ``already_ran`` keeps the failed turn's "send it again" off this reply (``run_turn``).
    return {**runner._proxy_error_result(
        f"This message had been sent to {at} before the chat moved. It is not known whether it ran there, so it was "
        "not run again. Tools may already have run: ask what was done before you ask for it again."),
        "failed": True, "completed": False, "error": "sent before", "already_ran": True, **recorded}


def _none_to_send(runner: Any, store: Any, home: Path, session_id: str, own: dict, dropped: list[dict], host: str,
                  recorded: dict) -> dict[str, Any]:
    """The result of a turn for *host* of which nothing is left to send: all that waited and its message *own* are
    *dropped*. This reply tells of *own*; the line of the others is owed, and a later one carries it. Blocking."""
    others = [entry for entry in dropped if entry["owner"] != own["owner"]]
    _tell_dropped(store, home, session_id, others, [], host)
    at = next(entry["to"] for entry in dropped if entry not in others)
    return _not_again(runner, store, home, session_id, own, at, recorded)


def _came_again_here(runner: Any, store: Any, home: Path, session_id: str, session_key: str, at: str, message: Any,
                     inbound_message_id: Optional[str], persist: Optional[dict], recorded: dict) -> dict[str, Any]:
    """The result of a turn that would run here and whose message was sent to *at* before (``_sent_before``). Its files
    are taken too: a later turn must not find them. No turn runs here, so what waits beside it waits on for the next
    one; what of it was sent is a row of the record, and the older one. Blocking."""
    own = _entry(session_id, message, inbound_message_id, persist, _take_media(runner, session_key))
    _write_held(store, session_id, [entry for entry in waiting(home, session_id) if entry.get("to")], lambda _owners: None)
    return _not_again(runner, store, home, session_id, own, at, recorded)


def _has_earlier(store: Any, session_id: str, held: list) -> bool:
    """Whether the gateway's record of the chat has a message beside the rows of *held*. Those have not begun, as far as
    is known here, so a computer that holds nothing of the chat has lost nothing. Blocking."""
    from gateway.session_transcript import TranscriptReadError
    ids = {part for entry in held for part in _part_ids(entry)}

    def of_held(row: dict) -> bool:
        mark = row.get("display_metadata") or {}
        return bool(owner := mark.get("gateway_input_owner")) and ids.issuperset(mark.get(ROW_PARTS) or [owner])
    try:
        rows = store.load_transcript(session_id, repair_alternation=False)
        return not any(map(of_held, rows)) or _spoken(row for row in rows if not of_held(row)) > 0
    except TranscriptReadError:
        return True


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
    wrote: list[dict] = []      # those of *held* whose row this turn wrote
    dropped: list[dict] = []    # those that were sent to another computer before (``_not_sent_elsewhere``)
    out: list[dict] = []        # what the computer is sent of *held*
    own = None
    let_go = _LetGo(home, session_id)
    recorded: dict[str, Any] = {"user_row_written": not message}

    def sent() -> None:
        """The turn is out. The computer may hold the message from now on and answer it with a later one, so it
        is in this gateway's record now, as the message of a turn that runs here is from that turn's start: a
        gateway that is stopped or killed before the turn ends would have no row of it, and the chat would be
        without it once it runs here again. On the thread that sent it: a stop of the turn does not end it."""
        if not (held or dropped):
            return
        try:
            names = _sent_now(held, out, str(pinned))
            _note_where(home, session_id, names)    # before ``_note_sent``, which can raise
            _note_sent(home, session_id, held, names, str(pinned))
            _tell_dropped(store, home, session_id, dropped, held, str(pinned))      # first: they are the older rows
            wrote[:] = _write_held(store, session_id, held, let_go.written)
        except Exception:   # health: allow BLE001 -- the turn is out; its end writes the row, as before
            # It waits on: a stop may have ended the turn, and then no end of it writes the row.
            logger.exception("fabric session %s: its message is not in the gateway's record yet", session_id)
            return
        if not held:
            return
        recorded.update(user_row_written=True, input_owners=[entry["owner"] for entry in held],
                        input_session_id=session_id)
        _stamp_event(held[-1]["owner"])

    async def refused_own() -> None:
        """This turn's message was not sent and the chat is told so: it waits no more."""
        if own is not None:
            await asyncio.to_thread(release, home, session_id, {own["owner"]})

    async def stopped_own() -> None:
        """The user stopped this turn: what was sent was stopped there too, and its message waits no more. The turn a
        restart resumes has none of its own: what it was resumed for was stopped."""
        await asyncio.to_thread(let_go.began)
        await asyncio.to_thread(release, home, session_id, {entry["owner"] for entry in ([own] if own else held)})
    try:
        pinned = on and await asyncio.to_thread(lambda: host_pin.resolve(store, session_key, config).host)
        media = await asyncio.to_thread(_take_media, runner, session_key) if pinned and still_current() else []
        recorded["user_row_written"] = not message and not media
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
            own = await asyncio.to_thread(_entry, session_id, message, inbound_message_id, persist, media)
            if own is not None:
                message = own["message"] or own["row"]["content"]
            held[:] = await asyncio.to_thread(_hold_or_go_on, home, session_id, own, pinned)
            held[:], dropped[:], out[:] = await asyncio.to_thread(_not_sent_elsewhere, home, session_id, held, str(pinned))
            if not held and own is not None:
                return await asyncio.to_thread(_none_to_send, runner, store, home, session_id, own, dropped, str(pinned), recorded)
            has_history = has_history and await asyncio.to_thread(_has_earlier, store, session_id, held)
            recorded["user_row_written"] = not held
            came_from = ""
        else:
            came_from = await asyncio.to_thread(_sent_before, home, session_id, inbound_message_id, persist)
        result = await hosts.run(
            config, store, session_key, home=home, profile=profile_name_for_home(home) or "default",
            session_id=session_id, message="\n\n".join(entry["message"] for entry in held) if held else message,
            context_prompt=ephemeral_prompt_for_turn(runner, source, context_prompt, channel_prompt) if pinned else "",
            platform=platform_value(getattr(source.platform, "value", source.platform)), chat=chat,
            token=await asyncio.to_thread(coordinator_token, config) if pinned else "",     # only a placed turn asks
            cancelled=lambda: not still_current(), has_history=has_history,
            pin=pinned or "", grew=grew,    # the pin the checks above saw: one set since waits for the next turn
            show=_shows(runner, source, still_current), on_sent=sent, on_began=let_go.began,
            runs_here=not came_from,
            # By the mark each message waits under, which a restart reads back from disk: the computer runs a
            # message once, whatever this gateway knows of an earlier send (it was killed before it wrote).
            deliveries=out)
        if result is not None:
            await asyncio.to_thread(let_go.began)
            if result.get("left_out") and recorded.get("input_owners"):
                recorded["input_owners"] = await asyncio.to_thread(
                    _ran_now, store, session_id, held, wrote, result["left_out"])
            await asyncio.to_thread(_end_writes_row, home, session_id, own, recorded)
        else:       # it runs here: what the chat is owed goes out before its reply
            await refused_own()
            _put_back(runner, session_key, media if still_current() else [])
            if came_from:
                await _say_owed(runner, source, home, session_id, still_current)
                return await asyncio.to_thread(_came_again_here, runner, store, home, session_id, session_key, came_from,
                                               message, inbound_message_id, persist, recorded)
            await asyncio.to_thread(_read_left, store, home, session_id, let_go, history)
            await _say_owed(runner, source, home, session_id, still_current)
            return None
    except (host_pin.PinnedHostUnavailable, host_pin.PinAskRefused, HostUnavailable, NotesUnreadable) as unavailable:
        await refused_own()
        return _refused(runner, str(unavailable))
    except host_pin.PinWaitCancelled:
        await refused_own()
        return {"final_response": "", "messages": [], "api_calls": 0, "tools": [], "interrupted": True, **recorded}
    except asyncio.CancelledError:
        # The user's /stop or /new ends the wait this way (the run is no longer current): the message they
        # stopped is not kept for a later turn. A gateway that stops keeps it: its restart sends it.
        if (own or held) and not still_current() and not getattr(runner, "_draining", False):
            await asyncio.shield(stopped_own())     # a second stop does not end it
        raise
    reply = result["final_response"]
    if reply:
        # In a message of its own, before the reply: its send result says whether the owner has the line, and only
        # then is it owed no more. A reply the gateway discards (the run is no longer current) says nothing. In
        # the reply itself where the chat's adapter shows nothing else.
        line = await _say_owed(runner, source, home, session_id, still_current, host=result["host"], with_reply=True)
        if line:
            reply = f"{line}\n\n{reply}"
    return _placed_result(runner, result, reply, message, session_id, recorded)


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
    ``display_kind``, ``display_metadata``), and ``sent``, the platform messages it is made of (``_parts``)."""
    placed = await _on_pinned_host(runner, history=history, channel_prompt=channel_prompt,
                                   inbound_message_id=inbound_message_id, persist=persist, **turn)
    if placed is not None or not runner._get_proxy_url():
        return placed
    return await runner._run_agent_via_proxy(history=history, event_message_id=event_message_id,
                                             scheduled_heartbeat=scheduled_heartbeat, **turn)
