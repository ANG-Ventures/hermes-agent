"""``hermes sessions message-id``: the platform id of one message the owner sent in this session, by words quoted from it.

For a shell command that must name a message without its author typing the digits. It fails closed: an id is printed
only when exactly one message of the owner's holds the words. The sender id the gateway recorded for a message decides
whose it is (``_Chat.owners``); only where it recorded nothing at all does the ``[Name]`` it put in front (``_his_labels``).
What the gateway put around the words (a reply's quote, channel context, a voice note's file line) is not his, nor is a
blockquote.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import sys
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any, Iterable, Literal, Mapping, Optional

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
_LABEL = re.compile(rf"(\A|{_AUDIO}\n\n)\[([^\]\n]+)\](?: |\Z)")
_NOT_SAID = re.compile(rf"{_AUDIO}|\(The user sent a message with no text content\)|^[ \t]*(?:>>>.*\Z|>[^\n]*)", re.DOTALL | re.MULTILINE)
# The id the gateway puts in a Slack label. Names lose their ``|``, so a batch's label (several ids) does not match.
_SLACK_LABEL = re.compile(r"[^|]*\| Slack user <@([^>|]+)>")
# Where a reply's quote and the channel context end. Twice in one: words of the message may be taken for the wrapper.
_REPLY_END, _CONTEXT_END = '"]\n\n', "\n\n[New message]\n"
# A user or message id as ``privacy.redact_pii`` leaves it in a steer's envelope (``gateway.session._hash_id``).
_HASHED_USER, _HASHED_ID = re.compile(r"user_[0-9a-f]{12}"), re.compile(r"[0-9a-f]{12}")


@dataclass(frozen=True)
class _Message:
    id: str
    at: float
    text: str  # the sender's words on one line
    owners: bool
    hashed: bool = False  # ``id`` is the hash of the platform's: never printed
    label: Optional[str] = None  # the name in the ``[Name] `` the gateway put in front
    known_by: Optional[Literal["id", "label"]] = None  # what says who sent it: a recorded id, or with no record the label

    def shown(self) -> dict[str, str]:
        return {"time": datetime.fromtimestamp(self.at).isoformat(sep=" ", timespec="milliseconds"), "text": self.text[:_SHOWN]}


@dataclass(frozen=True)
class _Chat:
    ids: frozenset[str]  # the owner's
    opener: Optional[str]  # his name as the session was opened under it; None when someone else opened it
    his_alone: bool  # a direct chat of one person, which the owner opened
    labelled: bool  # the gateway puts ``[Name] `` in front of each message

    def owners(self, sender_id: Any) -> bool:
        """Whose a message is by its record: *sender_id* is what the gateway recorded for that very message, None when it
        recorded no id. Text is never asked."""
        return self.his_alone if sender_id is None else str(sender_id) in self.ids


def _chat(session: Any) -> _Chat:
    """The owner is ``gateway.owner_reach.owner_ids`` of the chat's platform, else the person the session belongs to. A
    chat whose type the store does not name counts as shared."""
    from gateway.owner_reach import configured_owner_ids
    from gateway.platforms.helpers import tag_safe_display_name

    origin = session.origin or {}
    opener = str(origin.get("user_id") or session.user_id or "")
    ids = configured_owner_ids().get(str(origin.get("platform") or session.source)) or frozenset({opener} - {""})
    group_dm = bool(origin.get("shared_session"))
    direct = (session.chat_type or origin.get("chat_type")) == "dm" and not group_dm
    # A group session of one participant has his id in its key (``gateway.session.build_session_key``), and no labels.
    apart = any(person and f":{person}:" in f"{session.session_key}:" for person in (origin.get("user_id_alt"), opener))
    name = tag_safe_display_name(origin["user_name"]) if opener in ids and origin.get("user_name") else None
    return _Chat(ids, name, direct and opener in ids, group_dm or not (direct or apart))


def _his_labels(chat: _Chat, messages: Iterable[_Message]) -> frozenset[str]:
    """The labels that stand for the owner on a message with no record of its sender: the name he opened the session
    under, those on his recorded messages, and a Slack label with his id. One that a recorded message of someone else
    carries stands for nobody."""
    messages = list(messages)
    known = [m for m in messages if m.known_by == "id"]
    names = {chat.opener, *(m.label for m in known if m.owners)}
    names |= {m.label for m in messages if (slack := _SLACK_LABEL.fullmatch(m.label or "")) and slack[1] in chat.ids}
    others = {m.label for m in known if not m.owners}
    return frozenset(name for name in names if name is not None and name not in others)


def _said(text: str, labelled: bool) -> tuple[str, Optional[str]]:
    """``(words, label)``: *text* without what the gateway put around the sender's words, and the name it put there; None
    too when the text can have put it there."""
    text, unsure = text.strip(), False
    for lead in _LEADS:
        if match := lead.match(text):
            text, unsure = text[match.end():], unsure or match[0].count(_REPLY_END) > 1
    if text.startswith(("[Replying to", "[System note: ")) or _FILE_TEXT in text:
        return "", None  # a quote with no end, or a file's text: his words cannot be told from it
    if context := _CHANNEL_CONTEXT.search(text):
        text, unsure = text[:context.start()] + text[context.end():], unsure or context[0].count(_CONTEXT_END) > 1
    text = _ATTACHED.sub("", text).lstrip()
    label = _LABEL.search(text) if labelled else None
    if label:
        text = text[:label.start()] + label[1] + text[label.end():]
    return " ".join(_NOT_SAID.sub(" ", text).split()), label[2] if label and not unsure else None


def _may_quote(record: Mapping[str, Any]) -> bool:
    """Whether *record*'s message can hold a native Telegram quote, which its text does not show. ``quoted`` is None when
    the update could not say; a voice note has no text to quote in."""
    if record.get("platform") != "telegram" or "quoted" not in record or record["quoted"] is False:
        return False
    return bool(record["quoted"]) or record.get("kind") not in ("voice", "audio")


def _typed(row: Mapping[str, Any], metadata: Mapping[str, Any]) -> str:
    """What the adapter told apart as typed by the sender in a row that holds a native quote; "" when the row does not say."""
    text = flatten_message_text(row["content"])
    if row["origin"] == "human":
        return text  # all of it: what he quoted is in the reply pointer
    return "\n\n".join(part.text for part in parts_of({"content": text, "display_metadata": metadata}) or () if part.origin in HUMAN)


def _joined(row: Mapping[str, Any]) -> list[tuple[dict[str, Any], str]]:
    """``(origin, text)`` of each steer in *row* that names its message."""
    content = flatten_message_text(row["content"])
    steered = content if STEER_ORIGIN_HEADER in content else row["api_content"] or ""
    return [(origin, words) for origin, words in steer_origins(steer_marker_text(steered) or steered)
            if origin.get("message_id") is not None]


def _steered(origin: Mapping[str, Any], words: str, record: Mapping[str, Any], at: float, chat: _Chat) -> _Message:
    """One steer. Its envelope's ids are hashed for the model under ``privacy.redact_pii``: then *record*, the adapter's
    account of one message of the row, has the platform's own when it is this message."""
    from gateway.session import _hash_id, _hash_sender_id

    message_id, sender = str(origin["message_id"]), origin.get("user_id")
    hashed = bool(_HASHED_USER.fullmatch(str(sender)) or _HASHED_ID.fullmatch(message_id))
    recorded_id = record.get("message_id")
    own = recorded_id is not None and message_id == (_hash_id(str(recorded_id)) if hashed else str(recorded_id))
    if own and record.get("from_id") is not None:
        message_id, sender, hashed = str(recorded_id), record["from_id"], False
    elif hashed:
        chat = replace(chat, ids=frozenset(map(_hash_sender_id, chat.ids)))
    text, label = _said(words, chat.labelled)
    return _Message(message_id, at, "" if own and _may_quote(record) else text, not origin.get("from_bot") and chat.owners(sender),
                    hashed, label, None if sender is None else "id")


def _messages_of(row: Mapping[str, Any], chat: _Chat) -> Iterable[_Message]:
    """The platform messages *row* holds: one it names itself, or each steer joined into it."""
    try:
        metadata = json.loads(row["display_metadata"] or "{}") or {}
    except ValueError:
        metadata = {"inbound_record": {}}  # it may have held one
    recorded = "inbound_record" in metadata
    record, at = metadata.get("inbound_record") or {}, row["timestamp"]
    if joined := _joined(row):
        yield from (_steered(origin, words, record, at, chat) for origin, words in joined)
        return
    if row["platform_message_id"] is None:
        return
    row_id, quotes = str(row["platform_message_id"]), _may_quote(record)
    if record.get("merged"):
        # The text is several messages' and the row's id can be a later one's. The record is of one of them, whole.
        if record.get("message_id") is not None and record.get("from_id") is not None:
            words = "" if quotes else record.get("text") or record.get("transcript") or ""
            yield _Message(str(record["message_id"]), at, _said(words, False)[0], chat.owners(record["from_id"]))
        yield _Message(row_id, at, _said(flatten_message_text(row["content"]), chat.labelled)[0], False)
        return
    text = _typed(row, metadata) if quotes else flatten_message_text(row["content"])
    words, label = _said(text, chat.labelled)
    if recorded:
        sender = record.get("from_id")
        yield _Message(row_id, at, words, sender is not None and chat.owners(sender), label=label, known_by=None if sender is None else "id")
    else:
        yield _Message(row_id, at, words, chat.owners(None), label=label, known_by="label")


def _words(text: str) -> str:
    """*text* as its words with one space around each, so that a quote is found at word boundaries only."""
    return " ".join(("", *re.findall(r"[^\W_]+", text.casefold()), ""))


def _read(path: Any, session_id: str) -> Optional[list[_Message]]:
    """The session's messages, one per id; ``None`` when the store has no such session."""
    from persistence_assembly import open_persistence_reader

    with open_persistence_reader(path) as store:
        session = store.sessions.get(session_id)
        if session is None:
            return None
        rows = store.fork.person_message_rows(session_id)
    chat = _chat(session)
    found = [message for row in rows for message in _messages_of(row, chat)]
    his = _his_labels(chat, found)
    messages: dict[str, _Message] = {}
    for message in found:
        if message.known_by == "label" and message.label in his:
            message = replace(message, owners=True)
        messages.setdefault(message.id, message)  # a later row of the same id is compaction's copy, which can hold more
    return list(messages.values())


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
        messages = _read(path, session_id)
    except (sqlite3.Error, *STORE_FAILURES) as exc:
        return _fail(f"could not read {shown_path} ({exc}).")
    if messages is None:
        return _fail(f"session {session_id} is not in {shown_path}.")

    holding = [m for m in messages if quoted in _words(m.text) and since <= m.at < before]
    found = [m for m in holding if m.owners]
    if len(found) == 1 and not found[0].hashed:
        print(json.dumps({"id": found[0].id, **found[0].shown()}, ensure_ascii=False) if args.json else found[0].id)
        return 0
    if not found:
        others = f" {len(holding)} from someone else or an unknown sender do." if holding else ""
        why = f"No message of the owner's in this session holds these words.{others}"
    elif len(found) == 1:
        why = "The message that holds these words is stored with a hashed id only (privacy.redact_pii), so there is no id to print."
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
                    "on stderr). In a chat of several people a message is yours by the sender id recorded for it; where the "
                    "platform records none, by your name in front of it. Read-only. Use it as: "
                    "id=$(hermes sessions message-id \"words\") && command \"$id\"")
    parser.add_argument("words", nargs="+", metavar="WORDS", help="Words quoted from the message")
    parser.add_argument("--since", metavar="TIME", help="Only messages at or after TIME: a duration ago like '2h' or "
                                                        "'30m', or an ISO timestamp such as a listed one")
    parser.add_argument("--before", metavar="TIME", help="Only messages before TIME (same forms)")
    add_json_flag(parser, "Print a JSON object: id, time and the first 60 characters, or error and matches")
