"""Who wrote the user side of a turn, carried from the dispatcher into the recipient's turn.

The dispatcher sets ``HERMES_TURN_AUTHOR`` on the recipient's one-shot subprocess only. A cached
gateway agent sees several authors over its lifetime, so the author is read per turn, never per agent.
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
            senders = raw.get("senders")   # the same people as ``(id, name)``, before ``names`` told them apart
            if isinstance(senders, (list, tuple)) and all(isinstance(s, (list, tuple)) and len(s) == 2 for s in senders):
                author["senders"] = [[_clean_text(i), _clean_text(n)] for i, n in senders]   # lists: the card mask skips tuples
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


def sender_names(groups: Any) -> list[list[str]]:
    """The name to show for each ``(id, name)`` of *groups* (one group per message). Two accounts that show the same
    name are told apart by their ids."""
    shown = [[(i, " ".join((_clean_text(n) or _clean_text(i) or UNKNOWN_SENDER).split())) for i, n in g] for g in groups]
    accounts: dict[str, set] = {}
    for sender_id, name in (s for group in shown for s in group if s[0]):   # no id: maybe the same person
        accounts.setdefault(name, set()).add(sender_id)
    return [[f"{n} ({i})" if i and len(accounts[n]) > 1 else n for i, n in group] for group in shown]


def note_corrections(agent: Any, opener: str, corrections: Any) -> None:
    """Remember who wrote what in a turn whose text *opener* gains *corrections*, ``(senders, text)`` each
    (``interrupt_control.steer_senders``). ``build_turn_context`` starts every turn without any."""
    agent._turn_words = [*(vars(agent).get("_turn_words") or [(None, opener)]), *corrections]


def turn_speakers(author: Optional[dict[str, Any]], words: Any, *, machinery: bool = False) -> Optional[list]:
    """``[{"names", "text"}]`` of a turn that holds somebody's words besides its *author*'s, the opening text first;
    None when nobody else is known to have written in it. *words* is what ``note_corrections`` kept."""
    author = author or {}
    joined = [who for who, _text in (words or ())[1:] if who]
    if not joined or (not machinery and author.get("id") and all(len(w) == 1 and w[0][0] == author["id"] for w in joined)):
        return None

    batch = author.get("senders") or [(None, name) for name in author.get("names") or ()]
    opener = ((None, MACHINERY_SENDER),) if machinery else batch or ((author.get("id"), author.get("name")),)
    first, *others = sender_names([opener, *(who or ((None, None),) for who, _text in words[1:])])
    if author.get("is_bot") and not machinery:
        first = [f"bot {n}" for n in first]
    return [{"names": who, "text": text} for who, (_senders, text) in zip([first, *others], words)]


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
