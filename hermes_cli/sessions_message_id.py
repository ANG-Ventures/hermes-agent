"""``hermes sessions message-id``: the platform id of one message the owner sent in this session, by words quoted from it.

For a shell command that must name a message without its author typing the digits. It fails closed: an id is printed
only when exactly one message of the owner's holds the words, and a message is his only by the sender id the gateway
recorded for it. What the gateway put around the words (a reply's quote, channel context, a voice note's file line) is
not his, nor is a blockquote.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import sys
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Iterable, Mapping, Optional

from session_rules.fork_markers import STEER_ORIGIN_HEADER, steer_origins
from session_rules.origin import HUMAN, parts_of
from session_rules.turns import flatten_message_text, steer_marker_text

_SHOWN = 60

# What the gateway writes in front of a person's words, outermost first (``gateway/run_inbound.py``,
# ``gateway/inbound_reply_context.py``). The reply quote runs to the LAST place it can end: it holds another message,
# so losing words of the reply is better than taking the quote for the reply.
_LEADS = tuple(re.compile(pattern, re.DOTALL) for pattern in (
    r"\[System note: .*?\n\n(?=\[[A-Z][a-z]{2} \d{4}-\d\d-\d\d )",
    r"\[[A-Z][a-z]{2} \d{4}-\d\d-\d\d \d\d:\d\d:\d\d [^\]\s]+\] ",
    r"\[Triggering message id: [^\n]*\]\n\n",
    r"Do not guess a reply destination when these fields are insufficient\.\n\n",
    r"\[Replying to.*\"\](?:\n\n|\Z)",
    r"\[Gateway note: this message may already have been answered [^\n]*\]\n\n",
))
_CHANNEL_CONTEXT = re.compile(
    r"^\[(?:Recent channel messages\]|Context around the replied-to message\]|Messages prefixed with \[unverified\]).*"
    r"\n\n\[New message\](?:\n|\Z)", re.DOTALL | re.MULTILINE)
_FILE_TEXT = "Its content has been included below."  # the note on an attached text file, whose text then follows
_ATTACHED = re.compile(  # at the start of a line, or behind the ``[Name] `` of a message that joined a turn
    r"(?:^|(?<=\] ))\[The user sent an?(?: image~.*?\n\[If you need a closer look, [^\n]*\]$| [^\n]*\]$)", re.DOTALL | re.MULTILINE)
_AUDIO = r"\[User sent audio: [^\n]*\]"
# ``[Name] `` of a shared chat (``inbound_record.label_sender``); behind a voice note's transcript when it has both,
# and then often the last thing in the text.
_LABEL = re.compile(rf"(\A|{_AUDIO}\n\n)\[[^\]\n]+\](?: |\Z)")
_NOT_SAID = re.compile(rf"{_AUDIO}|\(The user sent a message with no text content\)|^[ \t]*(?:>>>.*\Z|>[^\n]*)", re.DOTALL | re.MULTILINE)
# A user id as ``privacy.redact_pii`` leaves it in a steer's envelope (``gateway.session._hash_sender_id``).
_HASHED_USER = re.compile(r"user_[0-9a-f]{12}")


@dataclass(frozen=True)
class _Message:
    id: str
    at: float
    text: str  # the sender's words on one line
    sender: Optional[str]  # the id the gateway recorded for this very message; None: it recorded none

    def shown(self) -> dict[str, str]:
        return {"time": datetime.fromtimestamp(self.at).isoformat(sep=" ", timespec="milliseconds"), "text": self.text[:_SHOWN]}


def _owner_ids(session: Any) -> frozenset[str]:
    """``gateway.owner_reach.owner_ids`` of the chat's platform, else the person the session belongs to."""
    from gateway.owner_reach import configured_owner_ids

    origin = session.origin or {}
    # A Telegram channel post names no person: the adapter gives the channel's own id as its user's.
    nobody = {"", str(origin.get("chat_id"))} if origin.get("chat_type") == "channel" else {""}
    return (configured_owner_ids().get(str(origin.get("platform") or session.source))
            or frozenset({str(origin.get("user_id") or session.user_id or "")} - nobody))


def _labelled(session: Any) -> bool:
    """Whether the gateway puts ``[Name] `` in front of each message: in a shared chat, but not in a group session of one
    participant, which has his id in its key (``gateway.session.build_session_key``)."""
    origin = session.origin or {}
    if origin.get("shared_session"):
        return True
    people = (origin.get("user_id_alt"), origin.get("user_id") or session.user_id)
    return (session.chat_type or origin.get("chat_type")) != "dm" and not any(
        person and f":{person}:" in f"{session.session_key}:" for person in people)


def _said(text: str, labelled: bool) -> str:
    """*text* without what the gateway put around the sender's words."""
    text = text.strip()
    for lead in _LEADS:
        if match := lead.match(text):
            text = text[match.end():]
    if text.startswith(("[Replying to", "[System note: ")) or _FILE_TEXT in text:
        return ""  # a quote with no end, or a file's text: his words cannot be told from it
    text = _ATTACHED.sub("", _CHANNEL_CONTEXT.sub("", text, count=1)).lstrip()
    if labelled:
        text = _LABEL.sub(r"\1", text, count=1)
    return " ".join(_NOT_SAID.sub(" ", text).split())


def _may_quote(record: Mapping[str, Any]) -> bool:
    """Whether *record*'s message can hold another's words that its text does not show as such: a forward's, or a native
    Telegram quote. ``quoted`` is None when the update could not say; a voice note has no text to quote in."""
    if record.get("forwarded"):
        return True
    if record.get("platform") != "telegram" or "quoted" not in record or record["quoted"] is False:
        return False
    return bool(record["quoted"]) or record.get("kind") not in ("voice", "audio")


def _recorded_words(record: Mapping[str, Any]) -> str:
    """What the sender of a Discord message typed and said in it, by the adapter's account (``gateway.inbound_record``).
    The row's text also has what was heard in a voice note on the message he replied to, and does not say whose it is."""
    from gateway.inbound_record import said

    own = said(record.get("text") or "", forwarded=record.get("forwarded"))
    return " ".join(" ".join((record.get("transcript") or "", *(one.typed for one in own))).split())


def _row_words(row: Mapping[str, Any], metadata: Mapping[str, Any], quotes: bool, labelled: bool) -> str:
    """The sender's words in a row of one message. Of one that *quotes*, what the adapter told apart as typed by him; ""
    when the row does not say. A row that is ``human`` as a whole quotes in its reply pointer only."""
    record = metadata.get("inbound_record") or {}
    if record.get("platform") == "discord" and not record.get("merged"):
        return _recorded_words(record)
    text = flatten_message_text(row["content"])
    if not quotes or row["origin"] == "human":
        return _said(text, labelled)
    parts = parts_of({"content": text, "display_metadata": metadata}) or ()
    return _said("\n\n".join(part.text for part in parts if part.origin in HUMAN), False)  # the label is a part of its own


def _joined(row: Mapping[str, Any]) -> list[tuple[dict[str, Any], str]]:
    """``(origin, text)`` of each steer in *row* that names its message."""
    content = flatten_message_text(row["content"])
    steered = content if STEER_ORIGIN_HEADER in content else row["api_content"] or ""
    return [(origin, words) for origin, words in steer_origins(steer_marker_text(steered) or steered)
            if origin.get("message_id") is not None]


def _messages_of(row: Mapping[str, Any], labelled: bool) -> Iterable[_Message]:
    """The platform messages *row* holds: one it names itself, or each steer joined into it. Its record is the adapter's
    account of one message: the steer or, in a ``merged`` row, the message whose id it names, else the row's only one."""
    from gateway.session import _hash_id

    try:
        metadata = json.loads(row["display_metadata"] or "{}") or {}
    except ValueError:
        metadata = {}
    record, at = metadata.get("inbound_record") or {}, row["timestamp"]
    merged, quotes, recorded_id = bool(record.get("merged")), _may_quote(record), record.get("message_id")
    joined = _joined(row)
    for origin, words in joined:
        message_id, sender = str(origin["message_id"]), origin.get("user_id")
        own = recorded_id is not None and message_id in (str(recorded_id), _hash_id(str(recorded_id)))
        if own:  # the envelope's ids can be hashed (``privacy.redact_pii``), and its user the channel
            message_id, sender = str(recorded_id), record.get("from_id")
        elif _HASHED_USER.fullmatch(str(sender)):
            sender = None
        yield _Message(message_id, at, "" if own and quotes else _said(words, labelled),
                       "" if origin.get("from_bot") else sender and str(sender))
    if merged and recorded_id is not None:  # ``_read`` keeps a steer above with the same id
        words = "" if quotes else record.get("text") or record.get("transcript") or ""
        yield _Message(str(recorded_id), at, _said(words, False), record.get("from_id"))
    if not joined and row["platform_message_id"] is not None:  # a merged row's id can be a later message's
        yield _Message(str(row["platform_message_id"]), at, _row_words(row, metadata, quotes, labelled),
                       None if merged else record.get("from_id"))


def _words(text: str) -> str:
    """*text* as its words with one space around each, so that a quote is found at word boundaries only."""
    return " ".join(("", *re.findall(r"[^\W_]+", text.casefold()), ""))


def _read(path: Any, session_id: str) -> Optional[tuple[frozenset[str], list[_Message]]]:
    """The owner's ids and the session's messages, one per id; ``None`` when the store has no such session."""
    from persistence_assembly import open_persistence_reader

    with open_persistence_reader(path) as store:
        session = store.sessions.get(session_id)
        if session is None:
            return None
        rows = store.fork.person_message_rows(session_id)
    labelled = _labelled(session)
    messages: dict[str, _Message] = {}
    for row in rows:
        for message in _messages_of(row, labelled):
            messages.setdefault(message.id, message)  # a later row of the same id is compaction's copy, which can hold more
    return _owner_ids(session), list(messages.values())


def _fail(text: str, status: int = 1) -> int:
    print(f"Error: {text}", file=sys.stderr)
    return status


def cmd_message_id(args: Any) -> int:
    from persistence import STORE_FAILURES
    from hermes_cli.session_filters import parse_point_in_time
    from hermes_constants import display_hermes_home, get_hermes_home

    quoted = _words(" ".join(args.words))
    if not quoted.strip():
        return _fail("quote at least one word of the message.", 2)
    try:
        since = parse_point_in_time(args.since, "--since") if args.since else float("-inf")
        before = parse_point_in_time(args.before, "--before") if args.before else float("inf")
    except ValueError as exc:
        return _fail(str(exc), 2)
    session_id = os.environ.get("HERMES_SESSION_ID", "").strip()
    if not session_id:
        return _fail("HERMES_SESSION_ID is not set; run this from a command of the session.")
    path, shown_path = get_hermes_home() / "state.db", f"{display_hermes_home()}/state.db"
    if not path.exists():
        return _fail(f"no session database at {shown_path}.")
    try:
        read = _read(path, session_id)
    except (sqlite3.Error, *STORE_FAILURES) as exc:
        return _fail(f"could not read {shown_path} ({exc}).")
    if read is None:
        return _fail(f"session {session_id} is not in {shown_path}.")

    owner_ids, messages = read
    holding = [m for m in messages if quoted in _words(m.text) and since <= m.at < before]
    found = [m for m in holding if m.sender in owner_ids]
    if len(found) == 1:
        print(json.dumps({"id": found[0].id, **found[0].shown()}, ensure_ascii=False) if args.json else found[0].id)
        return 0
    if not found:
        unknown = sum(m.sender is None for m in holding)
        others = f" {len(holding)} from someone else do." if holding else ""
        why = (f"{unknown} messages hold these words but the store has no sender recorded for them." if unknown
               else f"No message of the owner's in this session holds these words.{others}")
    else:
        why = f"{len(found)} messages hold these words. Quote more of the one you mean, or narrow with --since / --before."
    if args.json:
        print(json.dumps({"error": why, "matches": [m.shown() for m in found]}, ensure_ascii=False))
        return 1
    print("\n".join([why, *("  {time}  {text}".format(**m.shown()) for m in found)]), file=sys.stderr)
    return 1


def add_message_id_parser(sessions_subparsers: Any) -> None:
    from hermes_cli.subcommands._shared import add_json_flag

    parser = sessions_subparsers.add_parser(
        "message-id", help="Print the platform message id of one message you sent in this session, found by its words",
        description="Print the platform message id of the one message of the owner's in the current session "
                    "(HERMES_SESSION_ID) that holds WORDS, messages that joined a running turn included. WORDS match as "
                    "whole words, in order and next to each other; case, spacing and punctuation do not count, and one "
                    "word is enough when only one message has it. Text he quoted or replied to does not count. With no "
                    "match, or several, it prints no id and exits 1 (several: the time and first 60 characters of each, "
                    "on stderr). A message is yours only by the sender id recorded for it. Read-only. Use it as: id=$(hermes sessions message-id \"words\") && command \"$id\"")
    parser.add_argument("words", nargs="+", metavar="WORDS", help="Words quoted from the message")
    parser.add_argument("--since", metavar="TIME", help="Only messages at or after TIME: a duration ago like '2h' or "
                                                        "'30m', or an ISO timestamp such as a listed one")
    parser.add_argument("--before", metavar="TIME", help="Only messages before TIME (same forms)")
    add_json_flag(parser, "Print a JSON object: id, time and the first 60 characters, or error and matches")
