"""``hermes sessions message-id``: the platform id of one message the owner sent in this session, by words quoted from it.

For a shell command that must name a message without its author typing the digits. It fails closed: an id is printed
only when exactly one message of the owner's holds the words. What the gateway put around them (a reply's quote, channel
context, a blockquote, a voice note's file line) is not his, and a message whose sender cannot be told is not either.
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
# ``[Name] `` of a shared chat (``inbound_record.label_sender``); behind a voice note's transcript when it has both.
_LABEL = re.compile(rf"(\A|{_AUDIO}\n\n)\[([^\]\n]+)\] ")
_NOT_SAID = re.compile(rf"{_AUDIO}|\(The user sent a message with no text content\)|^[ \t]*(?:>>>.*\Z|>[^\n]*)", re.DOTALL | re.MULTILINE)
_SLACK_ID = re.compile(r" \| Slack user <@([^>]+)>\Z")


@dataclass(frozen=True)
class _Message:
    id: str
    at: float
    text: str  # the sender's words on one line
    owners: bool

    def shown(self) -> dict[str, str]:
        return {"time": datetime.fromtimestamp(self.at).isoformat(sep=" ", timespec="milliseconds"), "text": self.text[:_SHOWN]}


@dataclass(frozen=True)
class _Owner:
    ids: frozenset[str]
    names: frozenset[str]  # each ``[Name]`` he has in this shared chat
    opened: bool  # the session is his, so a message that names no sender is too

    def sent(self, sender_id: Optional[str], label: Optional[str], *, mixed: bool) -> bool:
        if label and (slack := _SLACK_ID.search(label)):
            sender_id, label = slack[1], None
        if sender_id is not None and not mixed:
            return sender_id in self.ids
        return label in self.names if label else self.opened


def _owner(session: Any, rows: Iterable[Mapping[str, Any]]) -> _Owner:
    """``gateway.owner_reach.owner_ids`` of the chat's platform, else the person the session belongs to. His names are
    the one the session was opened under and those on messages that joined a turn, which carry their sender's id."""
    from gateway.owner_reach import configured_owner_ids
    from gateway.platforms.helpers import tag_safe_display_name

    origin = session.origin or {}
    opener = str(origin.get("user_id") or session.user_id or "")
    ids = configured_owner_ids().get(str(origin.get("platform") or session.source)) or frozenset({opener} - {""})
    names = {_said(words)[1] for row in rows for joined, words in _joined(row)
             if str(joined.get("user_id")) in ids and not joined.get("from_bot")}
    if opener in ids and origin.get("user_name"):
        names.add(tag_safe_display_name(origin["user_name"]))
    return _Owner(ids, frozenset(names - {None}), opener in ids)


def _said(text: str) -> tuple[str, Optional[str]]:
    """``(words, label)``: *text* without what the gateway put around the sender's words, and the name it put there."""
    text = text.strip()
    for lead in _LEADS:
        if match := lead.match(text):
            text = text[match.end():]
    if text.startswith(("[Replying to", "[System note: ")) or _FILE_TEXT in text:
        return "", None  # a quote with no end, or a file's text: his words cannot be told from it
    text = _ATTACHED.sub("", _CHANNEL_CONTEXT.sub("", text, count=1)).lstrip()
    label = _LABEL.search(text)
    if label:
        text = text[:label.start()] + label[1] + text[label.end():]
    return " ".join(_NOT_SAID.sub(" ", text).split()), label[2] if label else None


def _joined(row: Mapping[str, Any]) -> list[tuple[dict[str, Any], str]]:
    """``(origin, text)`` of each steer in *row* that names its message."""
    content = flatten_message_text(row["content"])
    steered = content if STEER_ORIGIN_HEADER in content else row["api_content"] or ""
    return [(origin, words) for origin, words in steer_origins(steer_marker_text(steered) or steered)
            if origin.get("message_id") is not None]


def _messages_of(row: Mapping[str, Any], owner: _Owner) -> Iterable[_Message]:
    """The platform messages *row* holds: one it names itself, or each steer joined into it."""
    joined = _joined(row)
    for origin, words in joined:
        text, label = _said(words)
        sender = origin.get("user_id")
        yield _Message(str(origin["message_id"]), row["timestamp"], text, not origin.get("from_bot") and owner.sent(
            None if sender is None else str(sender), label, mixed=False))
    if joined or row["platform_message_id"] is None:
        return
    try:
        record = (json.loads(row["display_metadata"] or "{}") or {}).get("inbound_record") or {}
    except ValueError:
        record = {}
    text, label = _said(flatten_message_text(row["content"]))
    yield _Message(str(row["platform_message_id"]), row["timestamp"], text,
                   owner.sent(record.get("from_id"), label, mixed=bool(record.get("merged"))))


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
    owner = _owner(session, rows)
    messages: dict[str, _Message] = {}
    for row in rows:
        for message in _messages_of(row, owner):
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
    if len(found) == 1:
        print(json.dumps({"id": found[0].id, **found[0].shown()}, ensure_ascii=False) if args.json else found[0].id)
        return 0
    if not found:
        others = f" {len(holding)} from someone else or an unknown sender do." if holding else ""
        why = f"No message of the owner's in this session holds these words.{others}"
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
                    "on stderr). Read-only. Use it as: id=$(hermes sessions message-id \"words\") && command \"$id\"")
    parser.add_argument("words", nargs="+", metavar="WORDS", help="Words quoted from the message")
    parser.add_argument("--since", metavar="TIME", help="Only messages at or after TIME: a duration ago like '2h' or "
                                                        "'30m', or an ISO timestamp such as a listed one")
    parser.add_argument("--before", metavar="TIME", help="Only messages before TIME (same forms)")
    add_json_flag(parser, "Print a JSON object: id, time and the first 60 characters, or error and matches")
