"""Who wrote the user side of a turn, carried from the dispatcher into the recipient's turn.

The dispatcher sets ``HERMES_TURN_AUTHOR`` on the recipient's one-shot subprocess only. A cached
gateway agent sees several authors over its lifetime, so the author is read per turn, never per agent.

Which chat messages a turn came from (memory provenance) is computed from a list of validated contributions, one per
text the turn holds (``gateway.inbound_record.chat_message``), never from a delivery record (``Sent``, an inbound record,
a row's message id). An unknown contribution makes the whole turn name none until it is removed (``joined_messages``).
"""

from __future__ import annotations

import json
import os
import socket
import unicodedata
from typing import Any, Dict, Mapping, MutableMapping, Optional

TURN_AUTHOR_ENV = "HERMES_TURN_AUTHOR"

UNKNOWN_SENDER = "an unknown sender"
MACHINERY_SENDER = "an automatic notice"  # text the runtime wrote, not a person
# Senders of a text: ``(id, name)`` each, ``(id, name, True)`` for a bot. These two stand for nobody in particular.
UNKNOWN = ((None, None),)
NOTICE = ((None, MACHINERY_SENDER),)
_BOT = "bot "
# Between the messages of a joined text: steers, or corrections handed back together (``_redirect_text``).
_PART_GAPS = ("\n\n[Additional user correction]\n", "\n")

# Letters and symbols that show as nothing, and the letters a memory provider drops because they look like a colon.
_UNSEEN = "\u115f\u1160\u3164\uffa0\u2800" + "\u02d0\ua4fd\u0903\u0a83"

_MAX_FIELD_LEN = 200
_MAX_CHAIN_HOPS = 1000


_DROPPED_CATEGORIES = frozenset({"Cc", "Cs", "Cn", "Co"})
_TRUTHY = frozenset({"true", "1", "yes"})


def _clean_text(value: Any) -> Optional[str]:
    """Strip whitespace, control and unassigned characters, then cap the length. None when nothing is left.
    Format characters and non-breaking spaces stay so emoji sequences and display names survive."""
    if not isinstance(value, str):
        return None
    text = "".join(ch for ch in value if unicodedata.category(ch) not in _DROPPED_CATEGORIES).strip()
    if not text:
        return None
    return text[:_MAX_FIELD_LEN]


def _bot_flag(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in _TRUTHY
    return isinstance(value, (bool, int)) and bool(value)


def bot_author_id(profile: str, origin: Optional[str] = None) -> str:
    """``bot:<profile>`` for a bot on the recipient's own install, ``bot:<origin>/<profile>`` for one on another
    install. The origin is the Desktop's connection id on a relayed dm and the sender's hostname on a peer dm."""
    origin = (origin or "").strip()
    return f"bot:{origin}/{profile}" if origin else f"bot:{profile}"


def local_origin() -> str:
    """This machine's hostname as an author-id origin, cleaned like any author field. Empty when unknown."""
    try:
        host = socket.gethostname()
    except Exception:
        return ""
    # A slash would split the id into a different origin and profile at parse time.
    return (_clean_text(host) or "").replace("/", "")


def parse_turn_author(raw: Any) -> Optional[dict[str, Any]]:
    """Normalize a dict or JSON string into ``{"id", "name", "is_bot"}``; None for anything else or without id and name.
    The id is whatever the transport knows the sender by: ``bot:<profile>`` on a bot-mode delivery inside one
    install, ``bot:<connection>/<profile>`` when the Desktop relayed it from another machine,
    ``bot:<hostname>/<profile>`` on a peer dm, the platform user id elsewhere.
    An ``origin`` field qualifies a bare ``bot:<profile>`` id the same way."""
    try:
        if isinstance(raw, (str, bytes)):
            raw = json.loads(raw)
        if not isinstance(raw, Mapping):
            return None
        author = {
            "id": _clean_text(raw.get("id")),
            "name": _clean_text(raw.get("name")),
            "is_bot": _bot_flag(raw.get("is_bot")),
        }
        if author["id"] is None and author["name"] is None:
            return None
        # Each sender of a turn merged from several people's messages: ``name`` joins them and is cut at the cap.
        names = raw.get("names")
        if isinstance(names, list) and (names := [name for n in names if (name := _clean_text(n))]):
            author["names"] = names
            senders = raw.get("senders")   # the same people as ``UNKNOWN`` describes, before ``names`` told them apart
            if isinstance(senders, (list, tuple)) and all(isinstance(s, (list, tuple)) and len(s) in (2, 3) for s in senders):
                author["senders"] = [[_clean_text(i), _clean_text(n), *([True] if any(map(_bot_flag, bot)) else [])]
                                     for i, n, *bot in senders]   # lists: the card mask skips tuples
        # Runtime-written chain fields of a bot-to-bot delivery (agent/bot_chain.py); never model input.
        hops = raw.get("hops")
        if isinstance(hops, int) and not isinstance(hops, bool) and 0 < hops <= _MAX_CHAIN_HOPS:
            author["hops"] = hops
        origin = _clean_text(raw.get("origin"))
        if origin and author["id"] and author["id"].startswith("bot:") and "/" not in author["id"]:
            author["id"] = _clean_text(bot_author_id(author["id"][len("bot:"):], origin))
        return author
    except Exception:
        return None


def _look(name: str) -> str:
    """What is left of *name* for a reader: its letters, digits and emoji in one case. Coarser than what a provider keeps
    of a name (mem0's ``attribution._plain``), so two names it writes alike are alike here too. One letter in two encodings
    (an accent of its own, full width) is one letter: NFKC, once what no reader sees is out from between them."""
    def kept(text: str, majors: str) -> str:
        return "".join(c for c in text if c not in _UNSEEN
                       and (unicodedata.category(c)[0] in majors or unicodedata.category(c) == "So"))
    return kept(unicodedata.normalize("NFKC", kept(name, "LMN")), "LN").casefold()


def sender_names(groups: Any) -> list[list[str]]:
    """The name to show for each sender of *groups* (one group per message), a bot's behind "bot". Two accounts whose
    names look the same are told apart by their ids."""
    shown = [[(i, " ".join((_clean_text(n) or _clean_text(i) or UNKNOWN_SENDER).split()), _BOT if any(bot) else "")
              for i, n, *bot in g] for g in groups]
    accounts: dict[str, set] = {}
    for sender_id, name, _bot in (s for group in shown for s in group if s[0]):   # no id: maybe the same person
        accounts.setdefault(_look(name), set()).add(sender_id)
    return [[f"{bot}{n} ({i})" if i and len(accounts[_look(n)]) > 1 else bot + n for i, n, bot in group] for group in shown]


def joined_names(names: Any) -> str:
    """*names* (``sender_names``) as one phrase, each once and the bots last: in "bot Relay and Lee" Lee reads as a bot."""
    return " and ".join(sorted(dict.fromkeys(names), key=lambda name: name.startswith(_BOT)))


def joint_senders(groups: Any) -> tuple:
    """Everyone who wrote in a text joined from several, ``steer_senders`` each. One nobody recorded a sender for is an
    unknown sender's: beside a known one it must not pass for his."""
    return tuple(dict.fromkeys(s for group in groups for s in group or UNKNOWN))


def is_notice(author: Optional[dict[str, Any]]) -> bool:
    """Whether a turn's only writer is ``NOTICE``: a notice handed back unread runs as a turn without its display kind."""
    return bool(author) and (author.get("id"), author.get("name")) == NOTICE[0]


def turn_is_shared(agent: Any) -> bool:
    """Whether several people write in the chat of *agent*'s turn. The gateway says it per turn: a group DM has chat_type
    "dm" too."""
    state = vars(agent)
    return state.get("_turn_shared") is True or (state.get("_chat_type") or "dm") != "dm"


def note_corrections(agent: Any, opener: str, corrections: Any) -> None:
    """Remember who wrote what in a turn whose text *opener* gains *corrections*, ``(senders, text)`` each
    (``interrupt_control.steer_senders``). ``build_turn_context`` starts every turn without any."""
    agent._turn_words = [*(vars(agent).get("_turn_words") or [(None, opener)]), *corrections]


def message_ids(message: dict[str, Any]) -> list[str]:
    return message.get("message_ids") or [message["message_id"]]


def with_message_ids(message: dict[str, Any], ids: list[str]) -> dict[str, Any]:
    """*message* with *ids*, the opener's first."""
    named = {**message, "message_id": ids[0], "message_ids": ids}
    return named if len(ids) > 1 else {key: value for key, value in named.items() if key != "message_ids"}


def joined_messages(contributions: Any) -> Optional[dict[str, Any]]:
    """The chat message, or messages, that *contributions* (``gateway.inbound_record.chat_message`` of each text) are
    together, the first one's ids leading. None without any, when one names none, or when they stand in two chats."""
    said = list(contributions)
    if not said or not all(said) or len({(one["platform"], one["chat_id"]) for one in said}) > 1:
        return None
    return with_message_ids(said[0], list(dict.fromkeys(i for one in said for i in message_ids(one))))


def contributions(parts: Any) -> tuple:
    """The chat message of each of *parts* (``SteerPart``), None for one that names none. A notice is nobody's message
    and contributes nothing."""
    return tuple(part.message for part in parts if part.senders != NOTICE)


def join_turn_messages(agent: Any, parts: Any) -> None:
    """*agent*'s turn took *parts* (``SteerPart``) in. ``_turn_messages`` holds ``(part, its chat message)`` each behind the
    opener's ``(None, message)``, which the gateway sets per turn; elsewhere there is none."""
    if (held := vars(agent).get("_turn_messages")) is not None:
        held += [(part, *contributions([part])) for part in parts if contributions([part])]


def drop_turn_messages(agent: Any, parts: Any) -> None:
    """*parts* leave the turn unread (``take_back_undispatched_steers``): it names what it did without them."""
    if (held := vars(agent).get("_turn_messages")) is not None:
        held[:] = [one for one in held if not any(one[0] is part for part in parts)]


def _messages(parts: Any, text: str) -> list:
    """*parts*, ``(senders, text)`` of each message, when *text* is those messages joined and nothing else; else []."""
    text, at = text.strip(), 0
    for n, (_who, said) in enumerate(parts or ()):   # no message begins with a line break, so the longer gap is no guess
        gap = next((gap for gap in _PART_GAPS if text.startswith(gap, at)), None) if n else ""
        if gap is None or not text.startswith(said, at + len(gap)):
            return []
        at += len(gap) + len(said)
    return list(parts) if at and at == len(text) else []


def _unlabelled(parts: Any, text: str) -> str:
    """*text* without the name the gateway put in front of it (``[Name] ``, ``gateway.inbound_record.label_sender``), when
    *parts* (its messages, as they were written) says who wrote it: the name is the chat's opener's, whoever wrote. Any
    other text is returned as it is."""
    for gap in _PART_GAPS if parts else ():
        said = gap.join(said for _who, said in parts)
        at = text.find(said) if said else len(text)   # a file without a word: the label ends the text
        while at >= 0:
            label = text.rfind("[", 0, at) if text.startswith("] ", max(at - 2, 0)) else -1
            if label >= 0 and not {"]", "\n"} & set(text[label:at - 2]):
                return text[:label] + text[at:]
            at = text.find(said, at + 1) if said else -1
    return text


def turn_speakers(author: Optional[dict[str, Any]], text: str, words: Any, *, parts: Any = (), machinery: bool = False,
                  shared: bool = False) -> Optional[list]:
    """``[{"names", "text", "during", "labelled"}]`` of a *shared* chat's turn that several wrote in, one per message; None for any
    other turn, except one whose text the gateway put a name in front of (``_unlabelled``): a single record, without that
    name. *words* is what ``note_corrections`` kept (``during`` the turn), *parts* the messages its opening *text* was
    joined from; unknown ones make one record with all their names. Words without a recorded sender (a Desktop or API
    client) are an unknown sender's. ``labelled``: the text may still begin with the name the gateway put there."""
    if not shared:
        return None
    author = author or {}
    (_none, labelled), *corrections = words or [(None, text)]
    opening = _unlabelled(parts, labelled)
    batch = author.get("senders") or [(None, name) for name in author.get("names") or ()]
    opener = NOTICE if machinery else batch or ((author.get("id"), author.get("name"), author.get("is_bot")),)
    said = _messages(parts, opening) or [(opener, opening)]
    groups = [who or UNKNOWN for who, _text in (*said, *corrections)]
    if opening == labelled and (len(groups) == 1 or len({s[0] or tuple(s[:2]) for group in groups for s in group}) == 1):
        return None
    return [{"names": names, "text": message, "during": n >= len(said), "labelled": n == 0 and opening == labelled}
            for n, (names, (_who, message)) in enumerate(zip(sender_names(groups), (*said, *corrections)))]


def turn_author_from_env(environ: Mapping[str, str] = os.environ) -> Optional[dict[str, Any]]:
    """The author the dispatcher placed in ``HERMES_TURN_AUTHOR``, or None."""
    return parse_turn_author(environ.get(TURN_AUTHOR_ENV))


def take_turn_author_from_env(environ: MutableMapping[str, str] = os.environ) -> Optional[dict[str, Any]]:
    """Read and remove ``HERMES_TURN_AUTHOR`` so subprocesses started during the turn do not inherit it."""
    return parse_turn_author(environ.pop(TURN_AUTHOR_ENV, None))


def turn_author_env(author: dict[str, Any]) -> dict[str, str]:
    """The environment entry a dispatcher merges into a child's env."""
    return {TURN_AUTHOR_ENV: json.dumps(author, separators=(",", ":"))}


def a2a_key(author: Optional[dict[str, Any]]) -> Optional[str]:
    """``a2a:<bot id>``, the shared name for a bot author's turns. None for a human or an id-less bot."""
    if not isinstance(author, dict) or not author.get("is_bot") or not author.get("id"):
        return None
    return f"a2a:{author['id']}"
