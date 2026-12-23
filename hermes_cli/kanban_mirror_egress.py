"""Egress projection and quarantine boundary for a mirrored kanban board (store slice 2, S2-C).

This module decides which bytes about a board may ever be handed to an outbound sender, and refuses
everything else with a deterministic code. It sends nothing itself: there is no client, token,
network import or destination built in. The sender (a later card) calls :func:`prepare` to build a
queued request and :func:`deliver` to hand the request's bytes to its own sink; both re-check the
gate. Nothing on a kanban verb path imports this module.

What may leave, all of it at once:

1. **Board owner enrollment.** The board owner's ``kanban_home()/config.yaml`` (never a profile's
   own file, a default-wide entry or an env var) must name the board twice::

       kanban:
         backend:
           boards:
             <slug>: linear-mirror
         mirror:
           boards:
             <slug>:
               namespace: sandbox-<name>
               destination: <id>

   The backend entry is classified by ``kanban_backend_setting`` (R1); only an exact
   ``linear-mirror`` passes. The ``mirror`` section is strict: exact keys, string values, the
   namespace a ``sandbox-`` name, and the destination equal to the one the CALLER designates. No
   destination is designated anywhere in this slice, so nothing can pass outside tests.
2. **Provenance-controlled fields only.** A card contributes its ``t_`` id, title, body (minus the
   kernel's ``origin:`` header, which carries chat and session identity), status,
   its comments' bodies in order and its parent links, nothing else: no session, chat, run,
   author, owner, lane, tenant, workspace, branch, project, board slug, result, attachment or
   timestamp. Every text field must be synthetic fixture text (:func:`is_synthetic_text`: words of
   :data:`SYNTHETIC_LEXICON` and short numbers only), so an enrolled board is still not permission
   to export real or arbitrary text. A field that is not is refused, never redacted or truncated.
3. **Complete request shape.** The rendered graph is serialized canonically and the serialized
   bytes are re-parsed and validated against the exact schema (:func:`validate_wire`) before the
   request is queued and again before it is handed to the sink.
4. **Fresh approval at send.** :func:`deliver` re-reads the enrollment; a request queued under an
   approval that was since withdrawn or changed is refused (``approval_revoked``).

Evidence (the returned :class:`Outcome` and this module's log lines) carries only rejection codes
and schema paths such as ``cards[1].comments[0].body``: never a value, a sample, a credential, an
attachment or the text of a sink's error.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

logger = logging.getLogger(__name__)

SCHEMA = "kanban-mirror-projection/1"
MIRROR_BACKEND = "linear-mirror"

# --- rejection codes (published; deterministic: the first failing check names the request) ---
CONFIG_UNKNOWN = "config_unknown"                # enrollment config malformed, wrong-typed or unrecognised
BOARD_NOT_ENROLLED = "board_not_enrolled"        # the board owner has not enrolled this board
BOARD_MISMATCH = "board_mismatch"                # the handle given is not the named board's database
NAMESPACE_NOT_SANDBOX = "namespace_not_sandbox"  # the enrolled namespace is not a sandbox- name
TARGET_UNAUTHORIZED = "target_unauthorized"      # no designated destination, or the board names another
APPROVAL_REVOKED = "approval_revoked"            # the enrollment changed or went away after queueing
CARD_MISSING = "card_missing"                    # a requested id is malformed or not on the board
GRAPH_LIMIT = "graph_limit"                      # too many cards or comments for one request
FIELD_UNAPPROVED = "field_unapproved"            # a text field is not synthetic fixture text
STATUS_UNAPPROVED = "status_unapproved"          # a status outside the allowlist
LINK_OUTSIDE_GRAPH = "link_outside_graph"        # a parent link to a card not in this request
SOURCE_UNREADABLE = "source_unreadable"          # reading the board failed; the error text is not kept
WIRE_SHAPE = "wire_shape"                        # the serialized request fails the exact schema
SINK_FAILED = "sink_failed"                      # the sink raised; its error text is not kept

REJECTION_CODES: tuple[str, ...] = (
    CONFIG_UNKNOWN, BOARD_NOT_ENROLLED, BOARD_MISMATCH, NAMESPACE_NOT_SANDBOX, TARGET_UNAUTHORIZED,
    APPROVAL_REVOKED, CARD_MISSING, GRAPH_LIMIT, FIELD_UNAPPROVED, STATUS_UNAPPROVED,
    LINK_OUTSIDE_GRAPH, SOURCE_UNREADABLE, WIRE_SHAPE, SINK_FAILED,
)

# Every status a card may leave with: the kernel's ``kanban_db.VALID_STATUSES`` plus ``backlog``, which no kernel verb
# writes but stored cards hold (the column takes any text; t_2a323da2). Each goes out as the team workflow state of
# the same name; ``Backlog`` is Linear's own default state, of type ``backlog``.
STATUSES = frozenset({"backlog", "triage", "todo", "scheduled", "ready", "running", "blocked", "review", "done",
                      "archived"})
# Stored on old cards too, and refused by name: a closed card is left out of an enrollment
# (``kanban_db_capture._LINEAR_INACTIVE``), so one gets here only as a sent card or a required parent.
REFUSED_STATUSES = frozenset({"cancelled"})
LINK_KINDS = frozenset({"blocks", "derived-from", "after-merge"})


def status_refusal(status: Any) -> str:
    """'' when ``status`` may leave, else the refusal: a known one is named, any other text is never repeated."""
    if status in STATUSES:
        return ""
    return f"egress:{STATUS_UNAPPROVED}:{status if status in REFUSED_STATUSES else 'status'}"


MAX_CARDS = 200
MAX_COMMENTS = 200
MAX_TITLE = 200
MAX_BODY = 8000
MAX_COMMENT = 4000
MAX_WIRE_BYTES = 4 * 1024 * 1024

_CARD_ID_RE = re.compile(r"t_[0-9a-f]{8}")
_NAMESPACE_RE = re.compile(r"sandbox-[a-z0-9]+(?:-[a-z0-9]+)*")
_DESTINATION_RE = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
_NAME_MAX = 48
_TOKEN_RE = re.compile(r"([a-z]+|[0-9]{1,4})[.,]?")

# The closed vocabulary of synthetic fixture text. Real card text almost never consists only of
# these words; a hostname, address, path, token, id or pasted attachment never can (none of them
# is a run of these words and short numbers separated by single spaces).
SYNTHETIC_LEXICON = frozenset("""
    alpha bravo charlie delta echo foxtrot golf hotel india juliet kilo lima mike november oscar
    papa quebec romeo sierra tango uniform victor whiskey xray yankee zulu
    synthetic fixture card comment step note item check sample record mirror test case
    red orange yellow green blue indigo violet amber silver copper
    one two three four five six seven eight nine ten
    a an the and or of to in on with for is was
""".split())


@dataclass(frozen=True)
class Enrollment:
    board: str
    namespace: str
    destination: str
    fingerprint: str  # identity of the approval the request was built under; never on the wire


@dataclass(frozen=True)
class QueuedRequest:
    board: str
    fingerprint: str
    wire: bytes


@dataclass(frozen=True)
class Outcome:
    ok: bool
    code: Optional[str] = None
    evidence: tuple[dict, ...] = ()


class _Deny(Exception):
    def __init__(self, code: str, path: str = "", cause: str = "") -> None:
        super().__init__(code)
        self.code, self.path, self.cause = code, path, cause


def _denied(stage: str, deny: _Deny) -> Outcome:
    record = {"stage": stage, "code": deny.code}
    if deny.path:
        record["path"] = deny.path
    if deny.cause:
        record["cause"] = deny.cause
    logger.warning("kanban mirror egress refused: stage=%s code=%s path=%s cause=%s",
                   stage, deny.code, deny.path or "-", deny.cause or "-")
    return Outcome(False, deny.code, (record,))


# --- synthetic fixture text --------------------------------------------------------------------

def is_synthetic_text(text: Any, *, max_len: int, allow_empty: bool = False) -> bool:
    """True when ``text`` is synthetic fixture text: lines of single-space-separated tokens, each a
    :data:`SYNTHETIC_LEXICON` word or a number of at most four digits, optionally followed by one
    ``.`` or ``,``. Blank lines are allowed; nothing else is (no other character, no tab)."""
    if not isinstance(text, str) or len(text) > max_len:
        return False
    if not text:
        return allow_empty
    for line in text.split("\n"):
        if not line:
            continue
        for token in line.split(" "):
            match = _TOKEN_RE.fullmatch(token)
            if match is None:
                return False
            word = match.group(1)
            if word[0].isalpha() and word not in SYNTHETIC_LEXICON:
                return False
    return True


def synthetic_text(seed: int, words: int) -> str:
    """Deterministic synthetic fixture text of ``words`` lexicon words (fixtures and tests)."""
    lexicon = sorted(SYNTHETIC_LEXICON)
    out = []
    for i in range(words):
        digest = hashlib.sha256(f"{seed}:{i}".encode("ascii")).digest()
        out.append(lexicon[int.from_bytes(digest[:4], "big") % len(lexicon)])
    return " ".join(out)


# --- the enrollment gate -----------------------------------------------------------------------

def _fingerprint(*parts: str) -> str:
    return hashlib.sha256(json.dumps([SCHEMA, *parts], separators=(",", ":")).encode("utf-8")).hexdigest()


def _gate(board: Any, designated_destination: Any) -> Enrollment:
    from hermes_cli import kanban_backend_setting as kbs
    from hermes_cli import kanban_db as kb

    try:
        slug = kb._normalize_board_slug(board) if isinstance(board, str) else None
    except ValueError:
        slug = None
    if not slug:
        raise _Deny(BOARD_NOT_ENROLLED)
    try:
        section = kbs._board_owner_kanban_section()
    except Exception:
        raise _Deny(CONFIG_UNKNOWN, "kanban") from None

    status, requested = kbs._entry(section, slug)
    if status == kbs.MISSING:
        raise _Deny(BOARD_NOT_ENROLLED, "kanban.backend.boards")
    # Exactly ``linear-mirror``, written for this board by the board owner. It is ``unknown`` to
    # the slice-1 setting (not a built STORE backend: every verb still runs on SQLite) and becomes
    # ``set`` once a later slice builds it; both are the same enrollment.
    if status not in (kbs.SET, kbs.UNKNOWN):
        raise _Deny(CONFIG_UNKNOWN, "kanban.backend")
    if requested != MIRROR_BACKEND:
        if status == kbs.SET:  # a built SQLite-only value: the owner chose no mirror
            raise _Deny(BOARD_NOT_ENROLLED, "kanban.backend.boards")
        raise _Deny(CONFIG_UNKNOWN, "kanban.backend.boards")

    if "mirror" not in section:
        raise _Deny(BOARD_NOT_ENROLLED, "kanban.mirror")
    mirror = section["mirror"]
    if not isinstance(mirror, dict) or set(map(str, mirror)) != {"boards"}:
        raise _Deny(CONFIG_UNKNOWN, "kanban.mirror")
    boards = mirror["boards"]
    if not isinstance(boards, dict) or not all(isinstance(k, str) for k in boards):
        raise _Deny(CONFIG_UNKNOWN, "kanban.mirror.boards")
    if slug not in boards:
        raise _Deny(BOARD_NOT_ENROLLED, "kanban.mirror.boards")
    entry = boards[slug]
    if not isinstance(entry, dict) or set(map(str, entry)) != {"namespace", "destination"}:
        raise _Deny(CONFIG_UNKNOWN, "kanban.mirror.boards.<board>")
    namespace, destination = entry["namespace"], entry["destination"]
    if not isinstance(namespace, str) or not isinstance(destination, str):
        raise _Deny(CONFIG_UNKNOWN, "kanban.mirror.boards.<board>")
    if len(namespace) > _NAME_MAX or not _NAMESPACE_RE.fullmatch(namespace):
        raise _Deny(NAMESPACE_NOT_SANDBOX, "kanban.mirror.boards.<board>.namespace")
    if (not isinstance(designated_destination, str) or len(designated_destination) > _NAME_MAX
            or not _DESTINATION_RE.fullmatch(designated_destination)):
        raise _Deny(TARGET_UNAUTHORIZED, "destination")
    if destination != designated_destination:
        raise _Deny(TARGET_UNAUTHORIZED, "kanban.mirror.boards.<board>.destination")
    return Enrollment(slug, namespace, destination, _fingerprint(slug, requested, namespace, destination))


def enrollment_gate(board: Any, *, designated_destination: Any) -> tuple[Optional[Enrollment], Outcome]:
    """Check the board owner's enrollment of ``board`` for ``designated_destination``; never raises."""
    try:
        return _gate(board, designated_destination), Outcome(True)
    except _Deny as deny:
        return None, _denied("gate", deny)


def _check_handle(conn: sqlite3.Connection, board: str) -> None:
    from hermes_cli import kanban_db as kb

    files = [row[2] for row in conn.execute("PRAGMA database_list") if row[1] == "main"]
    try:
        same = bool(files and files[0]) and Path(files[0]).resolve() == kb.kanban_db_path(board).resolve()
    except Exception:
        same = False
    if not same:
        raise _Deny(BOARD_MISMATCH)


# --- the projection ----------------------------------------------------------------------------

def _text(value: Any, path: str, *, max_len: int, allow_empty: bool = False) -> str:
    text = "" if value is None and allow_empty else value
    if not is_synthetic_text(text, max_len=max_len, allow_empty=allow_empty):
        raise _Deny(FIELD_UNAPPROVED, path)
    return text


def strip_origin_stamp(body: Any) -> Any:
    """``body`` without the kernel's ``origin: ...`` provenance header (its first non-empty line,
    the same rule as ``kanban_db._origin_line``) and the blank lines after it. The header names the
    creating platform, chat, chat id and session: implementation data that never leaves. Any other
    line, including a later ``origin:`` line, stays and is judged as text."""
    if not isinstance(body, str):
        return body
    lines = body.split("\n")
    i = 0
    while i < len(lines) and not lines[i].strip():
        i += 1
    if i == len(lines) or not lines[i].strip().lower().startswith("origin:"):
        return body
    rest = lines[i + 1:]
    while rest and not rest[0].strip():
        rest.pop(0)
    return "\n".join(rest)


def _render(conn: sqlite3.Connection, enrollment: Enrollment, card_ids: list[str]) -> dict:
    """The allowlisted graph: each card's id, title, body, status, comment bodies and parent links.

    Reads through the record store on the caller's handle; reads nothing else and copies no field
    it does not name."""
    from hermes_cli import kanban_db as kb

    store = kb.SqliteRecordStore(conn)
    wanted = set(card_ids)
    cards = []
    for i, card_id in enumerate(card_ids):
        where = f"cards[{i}]"
        task = store.get_task(card_id)
        if task is None:
            raise _Deny(CARD_MISSING, where)
        if task.status not in STATUSES:
            raise _Deny(STATUS_UNAPPROVED, f"{where}.status")
        comments = store.list_comments(card_id)
        if len(comments) > MAX_COMMENTS:
            raise _Deny(GRAPH_LIMIT, f"{where}.comments")
        links = []
        for parent, kind in store.parent_links(card_id):
            if parent not in wanted:
                raise _Deny(LINK_OUTSIDE_GRAPH, f"{where}.links")
            if kind not in LINK_KINDS:
                raise _Deny(WIRE_SHAPE, f"{where}.links")
            links.append({"kind": kind, "parent": parent})
        cards.append({
            "id": card_id,
            "title": _text(task.title, f"{where}.title", max_len=MAX_TITLE),
            "body": _text(strip_origin_stamp(task.body), f"{where}.body", max_len=MAX_BODY, allow_empty=True),
            "status": task.status,
            "comments": [
                {"seq": n, "body": _text(c.body, f"{where}.comments[{n}].body", max_len=MAX_COMMENT)}
                for n, c in enumerate(comments)
            ],
            "links": links,
        })
    return {"schema": SCHEMA, "namespace": enrollment.namespace,
            "destination": enrollment.destination, "cards": cards}


def serialize(graph: dict) -> bytes:
    """Canonical bytes of a rendered graph (sorted keys, no whitespace, ASCII)."""
    return json.dumps(graph, sort_keys=True, separators=(",", ":"), ensure_ascii=True,
                      allow_nan=False).encode("ascii")


# --- the complete-request validator ------------------------------------------------------------

def _no_duplicate_keys(pairs: list) -> dict:
    out = {}
    for key, value in pairs:
        if key in out:
            raise ValueError("duplicate key")
        out[key] = value
    return out


def _reject_constant(_name: str) -> Any:
    raise ValueError("non-finite number")


def _exact(obj: Any, keys: set) -> bool:
    return isinstance(obj, dict) and set(obj) == keys


def validate_wire(wire: Any, enrollment: Enrollment) -> Optional[str]:
    """Return the schema path of the first violation in the serialized request, or ``None``.

    Checks the complete bytes, not the object they came from: exact canonical encoding, exact key
    sets, types, the enrolled namespace and destination, id shapes, synthetic text, statuses and a
    closed link graph."""
    if not isinstance(wire, bytes) or not wire or len(wire) > MAX_WIRE_BYTES:
        return "$"
    try:
        doc = json.loads(wire.decode("ascii"), object_pairs_hook=_no_duplicate_keys,
                         parse_constant=_reject_constant)
    except (UnicodeDecodeError, ValueError):
        return "$"
    if not _exact(doc, {"schema", "namespace", "destination", "cards"}):
        return "$"
    if (doc["schema"] != SCHEMA or doc["namespace"] != enrollment.namespace
            or doc["destination"] != enrollment.destination):
        return "$.header"
    cards = doc["cards"]
    if not isinstance(cards, list) or not cards or len(cards) > MAX_CARDS:
        return "cards"
    ids = [c.get("id") if isinstance(c, dict) else None for c in cards]
    if len(set(map(str, ids))) != len(ids):
        return "cards"
    for i, card in enumerate(cards):
        where = f"cards[{i}]"
        if not _exact(card, {"id", "title", "body", "status", "comments", "links"}):
            return where
        if not isinstance(card["id"], str) or not _CARD_ID_RE.fullmatch(card["id"]):
            return f"{where}.id"
        if not is_synthetic_text(card["title"], max_len=MAX_TITLE):
            return f"{where}.title"
        if not is_synthetic_text(card["body"], max_len=MAX_BODY, allow_empty=True):
            return f"{where}.body"
        if card["status"] not in STATUSES:
            return f"{where}.status"
        comments = card["comments"]
        if not isinstance(comments, list) or len(comments) > MAX_COMMENTS:
            return f"{where}.comments"
        for n, comment in enumerate(comments):
            if (not _exact(comment, {"seq", "body"}) or type(comment["seq"]) is not int
                    or comment["seq"] != n
                    or not is_synthetic_text(comment["body"], max_len=MAX_COMMENT)):
                return f"{where}.comments[{n}]"
        links = card["links"]
        if not isinstance(links, list):
            return f"{where}.links"
        for n, link in enumerate(links):
            if (not _exact(link, {"kind", "parent"}) or link["kind"] not in LINK_KINDS
                    or not isinstance(link["parent"], str) or link["parent"] not in ids):
                return f"{where}.links[{n}]"
    if serialize(doc) != wire:
        return "$.encoding"
    return None


# --- the boundary ------------------------------------------------------------------------------

def prepare(conn: sqlite3.Connection, board: Any, card_ids: Iterable[str], *,
            designated_destination: Any) -> tuple[Optional[QueuedRequest], Outcome]:
    """Gate, project, serialize and validate ``card_ids`` of ``board`` on the caller's handle.

    Returns a queued request (bytes + the approval it was built under) or a refusal. Opens,
    commits and writes nothing; reads through the record store only."""
    try:
        enrollment = _gate(board, designated_destination)
        _check_handle(conn, enrollment.board)
        ids = list(dict.fromkeys(card_ids))
        if not ids or len(ids) > MAX_CARDS:
            raise _Deny(GRAPH_LIMIT, "cards")
        for i, card_id in enumerate(ids):
            if not isinstance(card_id, str) or not _CARD_ID_RE.fullmatch(card_id):
                raise _Deny(CARD_MISSING, f"cards[{i}]")
        try:
            graph = _render(conn, enrollment, ids)
        except _Deny:
            raise
        except Exception:
            raise _Deny(SOURCE_UNREADABLE) from None
        wire = serialize(graph)
        path = validate_wire(wire, enrollment)
        if path is not None:
            raise _Deny(WIRE_SHAPE, path)
    except _Deny as deny:
        return None, _denied("prepare", deny)
    return QueuedRequest(enrollment.board, enrollment.fingerprint, wire), Outcome(True)


def deliver(request: QueuedRequest, sink: Callable[[bytes], Any], *,
            designated_destination: Any) -> Outcome:
    """Hand a queued request's bytes to ``sink`` if its approval still holds and its bytes still
    validate. A sink error is reported as ``sink_failed`` without its text."""
    try:
        try:
            enrollment = _gate(request.board, designated_destination)
        except _Deny as deny:
            raise _Deny(APPROVAL_REVOKED, deny.path, cause=deny.code) from None
        if enrollment.fingerprint != request.fingerprint:
            raise _Deny(APPROVAL_REVOKED, cause="approval_changed")
        path = validate_wire(request.wire, enrollment)
        if path is not None:
            raise _Deny(WIRE_SHAPE, path)
        try:
            sink(request.wire)
        except Exception:
            raise _Deny(SINK_FAILED) from None
    except _Deny as deny:
        return _denied("deliver", deny)
    return Outcome(True)
