"""Linear backend W1: the real transports behind ``kanban_linear_out.Transport`` and ``kanban_linear_in.Transport``.

One :class:`LinearTransport` per board over :mod:`hermes_cli.linear_client`; the post is injected, so unit tests
replay recorded GraphQL replies and never touch the network.

* **Mapping.** A card is an issue (title, description, priority bucketed to Linear 1..4, local status as the team
  workflow state of the same name, outbound only); a comment is a Linear comment under the caller's id; a link lives
  ONLY in the child issue's metadata record with its exact kind (one of ``eg.LINK_KINDS``): no native relation, so
  links do not show in Linear's UI in this slice.
* **One metadata record per issue** (attachment url ``<URL_ROOT><namespace>/<card id>``): the card id and the exact
  source of every allowlisted card field sent; per comment only the hash of the sent body and its id (W6 F4; a
  record written before W6 keeps comment bodies and still reads). Status and priority read back from the LIVE
  issue; fields egress keeps in (assignee, comment author/time, the ``origin:`` header) are never sent and
  :meth:`read` takes them from the local row, so ``kanban_linear_out._matches`` compares like with like. Exception
  (t_d94d416c): with ``comment_attribution`` approved for the destination, a comment's exact stored author label and
  created_at ride in its index entry (``a``/``t``, :func:`attribution` judges them), informational only.
* **Guarded fields (B3).** Title, description and priority (its bucket) are the guarded tuple of
  ``kanban_linear_out``: an update carries only the ones whose local value differs from the confirmed tuple
  (``kanban_linear_out.unsent_fields``), so a person's priority over an unmoved local one is never sent over and
  inbound imports it. A live bucket equal to the local value's reads back as the exact local value.
* **Egress (T2).** Every outbound text and link kind passes :mod:`kanban_mirror_egress` BEFORE any request; a refusal
  raises :class:`TransportRefused`, kept in ``last_refusal`` as the card's pending reason.
* **Ids (T3).** Ids are the caller's remote id re-stamped as v4 (#1016). A create is create-only: "already exists" is
  read and compared, never updated over. Reads retry over :data:`READ_DELAYS` (reads lag writes).
* **Scope.** One viewer query at construction: either workspace id missing, or unequal, is refused before any write.
  Every issue node a reply carries passes :meth:`LinearTransport._scoped` (team id equal; missing never matches).
* **Native issues** (no metadata record) are counted in ``native_skipped`` and skipped, unless the board owner set
  ``intake_creators`` (t_4cc00b6b): then an issue a person created (not this app; no kanban record of any namespace)
  is handed to inbound's native intake. Such a card's remote id IS the person's issue (no echo issue is created);
  its intake-encoded local text has the decoded person's text as its Linear form (:meth:`LinearTransport._wire`).
* **The gate's transport.** :func:`build` gives ``kanban_linear_out.linear_gate`` the board's settings unbound; a
  flush binds them to the connection it runs on (this class reads and writes that board's OUT tables).
* **Batches (B1).** ``kanban_linear_out.flush_cards`` sends up to ``batch_size()`` revisions. Card/link batches use
  one read, one aliased mutation and one read-back. New comments add one batched provider read and one batched
  index write: simulated creates cannot authorize an index. With ``enrollment_profile: large``, both write phases
  split at the measured JSON request budget. Each revision confirms only on its own matching read-back.
* **Stored form (W7, card only).** IssueCreate / IssueUpdate ask for ``issue { id description }``. Successful
  replies to writes carrying text can record a card's sent/stored hashes; see :meth:`LinearTransport._ours`.
  Comments do not use mutation replies: their index binds the projected source bytes to the remote ID, and
  confirmation requires the app's comment and that exact index on read-back.
* **Viewer and Team** are read once per process and token (:data:`_MEMO`), not once per verb.
"""
from __future__ import annotations

import base64
import copy
import hashlib
import json
import re
import sqlite3
import time
import uuid
from dataclasses import dataclass
from typing import Any, Callable, Optional

from hermes_cli import kanban_backend_setting as settings
from hermes_cli import kanban_linear_comment_index as ci
from hermes_cli import kanban_db_capture as cap
from hermes_cli import kanban_linear_in as li
from hermes_cli import kanban_linear_intake as intake
from hermes_cli import kanban_linear_out as lo
from hermes_cli import kanban_linear_secret_release as sr
from hermes_cli import kanban_linear_split_index as si
from hermes_cli import kanban_mirror_egress as eg
from hermes_cli import linear_client as lc
from hermes_cli.kanban_linear_drift import DriftRead
from hermes_cli.kanban_linear_split_wire import SplitWire
from hermes_cli.kanban_linear_unarchive import ISSUE_ARCHIVED, ISSUE_ID_OPS, RestoreArchived
from hermes_cli.kanban_linear_write_batch import WriteBatch
from hermes_cli.kanban_linear_token import TOKEN_EARLY, CachedToken  # noqa: F401  (TOKEN_EARLY: read by its callers here)

LINEAR_API_URL = "https://api.linear.app/graphql"
SCHEMA = "hermes-kanban-linear/1"
URL_ROOT = "https://kanban.invalid/hermes/"
READ_DELAYS = (0.0, 0.5, 1.0, 2.0)
PAGE = 50
EPOCH = "1970-01-01T00:00:00.000Z"
_PRIORITY_IN = {1: 90, 2: 70, 3: 40, 4: 10, 0: 0}
_DUPLICATE = ("already exists", "conflict on insert")
BATCH = 25   # revisions per batch: one read, one mutation and one read-back request each (B1)
SPLIT_BATCH = 50   # t_e4777f23: a split board's, for half the requests
_MEMO: dict = {}   # (post, token, what) -> the Viewer / Team reply: read once per process and token
# t_4cc00b6b: the attachment listing carries its pageInfo (a record on a later page is never read as "no record") and
# the state its type (a person's issue in a completed/canceled state is never admitted to active triage).
_ISSUE = ("id title description priority updatedAt team { id } creator { id } state { name type }"
          " attachments(first: 50) { nodes { id url metadata } pageInfo { hasNextPage endCursor } }")
# t_b4f6da79: Linear User.app / User.active are non-null Booleans (operator provider read 2026-12-21); selected only on a
# moratorium_intake board, so no other board's request changes.
_ISSUE_CREATOR, _ISSUE_CREATOR_VERIFIED = "creator { id } state {", "creator { id app active } state {"
# t_f80c0382: a read by id also finds an archived issue (in the trash or not); the poll's listing leaves them out
_ISSUE_WITH_LINK_SOURCE = _ISSUE.replace("id url metadata", "id url metadata creator { id }") + " archivedAt trashed"
_COMMENTS = "nodes { id body user { id } } pageInfo { hasNextPage endCursor }"
_ATTACHMENTS = "nodes { id url metadata creator { id } } pageInfo { hasNextPage endCursor }"
_RECOVERY_ISSUES = ("query RecoveryIssues($team: ID!, $first: Int!, $after: String) { issues(first: $first,"
                    " after: $after, includeArchived: true, filter: { team: { id: { eq: $team } } }) {"
                    f" nodes {{ id title description team {{ id }} creator {{ id }} attachments(first: 50)"
                    f" {{ {_ATTACHMENTS} }} comments(first: 100) {{ {_COMMENTS} }} }}"
                    " pageInfo { hasNextPage endCursor } } }")
_RECOVERY_ATTACHMENTS = ("query RecoveryAttachments($id: String!, $after: String) { issue(id: $id)"
                         f" {{ id team {{ id }} attachments(first: 50, after: $after) {{ {_ATTACHMENTS} }} }} }}")
_RECOVERY_MAX_PAGES = 20_000  # a million issues; bounded even if a provider never ends the listing
# t_e97fdbfa: one fresh read of an issue's native state and incoming relations (see observe_native). Not in DOCS, so
# no batch, prefetch or memo path can alias or serve it; no updatedAt, history or cache field is selected.
NATIVE_OBSERVATION_OP = "IssueNativeObservation"
NATIVE_RELATIONS_FIRST = 50
_NATIVE_OBSERVATION = ("query IssueNativeObservation($id: String!) { issue(id: $id) { id archivedAt team { id }"
                       f" state {{ id name }} inverseRelations(first: {NATIVE_RELATIONS_FIRST}) {{ nodes {{ id type"
                       " issue { id team { id } state { type } } relatedIssue { id team { id } } } pageInfo { hasNextPage } } } }")
CARD_STATUSES = eg.STATUSES   # what a card record may carry: recovery and the stage reader read back what is sent
NATIVE_BLOCKS = "blocks"
NATIVE_NON_BLOCK_TYPES = frozenset({"duplicate", "related", "similar"})   # never read as a block
DOCS = {
    "Viewer": "query Viewer { viewer { id organization { id } } }",
    "Team": "query Team($id: String!) { team(id: $id) { id states(first: 100) { nodes { id name } } } }",
    "Issue": f"query Issue($id: String!) {{ issue(id: $id) {{ {_ISSUE_WITH_LINK_SOURCE} }} }}",
    "Comment": ("query Comment($id: String!) { comment(id: $id) { id body user { id } "
                f"issue {{ {_ISSUE_WITH_LINK_SOURCE} }} }} }}"),
    "Issues": ("query Issues($team: ID!, $since: DateTimeOrDuration!, $first: Int!, $after: String) { issues(first:"
               " $first, after: $after, orderBy: updatedAt, filter: { team: { id: { eq: $team } }, updatedAt: { gte:"
               f" $since }} }}) {{ nodes {{ {_ISSUE} history(first: 20) {{ nodes {{ createdAt actor {{ id }} }} }}"
               f" comments(first: 100) {{ {_COMMENTS} }} }} pageInfo {{ hasNextPage endCursor }} }} }}"),
    "Comments": (f"query Comments($id: String!, $after: String) {{ issue(id: $id) {{ id team {{ id }} comments(first:"
                 f" 100, after: $after) {{ {_COMMENTS} }} }} }}"),
    "IssueCreate": ("mutation IssueCreate($input: IssueCreateInput!) { issueCreate(input: $input) { success"
                    " issue { id description } } }"),
    "IssueUpdate": ("mutation IssueUpdate($id: String!, $input: IssueUpdateInput!) { issueUpdate(id: $id, input:"
                    " $input) { success issue { id description } } }"),
    "CommentCreate": "mutation CommentCreate($input: CommentCreateInput!) { commentCreate(input: $input) { success } }",
    "AttachmentCreate": ("mutation AttachmentCreate($input: AttachmentCreateInput!) { attachmentCreate(input: $input)"
                         " { success } }"),
    "IssueUnarchive": "mutation IssueUnarchive($id: String!) { issueUnarchive(id: $id) { success } }",
}
# B2: the first inbound page of a process also reads the team's workflow states (the Team reply), so an idle sync
# tick costs two requests (Viewer, this), not three. Same operation name: the reply is Issues' plus ``team``.
ISSUES_WITH_TEAM = DOCS["Issues"].replace(
    "query Issues($team: ID!, ", "query Issues($team: ID!, $teamId: String!, ").replace(
    ") { issues(first:", ") { team(id: $teamId) { id states(first: 100) { nodes { id name } } } issues(first:", 1)
# One aliased read of many issues and comments by id: a missing id is simply absent (a by-id field would error).
READ_BATCH = ("query ReadBatch($issues: [ID!], $comments: [ID!], $ni: Int!, $nc: Int!) {"
              " issues(first: $ni, includeArchived: true, filter: { id: { in: $issues } }) {"
              f" nodes {{ {_ISSUE_WITH_LINK_SOURCE} }} }}"
              " comments(first: $nc, includeArchived: true, filter: { id: { in: $comments } }) {"
              " nodes { id body user { id } issue { id team { id } } } } }")
# t_4ddd96ba: who moved the held cards' issues. The issue as every read has it, with its state's id and its history.
STATUS_MOVES = ("query StatusMoves($issues: [ID!], $n: Int!) { issues(first: $n, includeArchived: true,"
                " filter: { id: { in: $issues } }) { nodes { "
                + _ISSUE_WITH_LINK_SOURCE.replace("state { name type }", "state { id name type }")
                + " history(first: 10) { nodes { id createdAt actorId botActor { id } toStateId } } } } }")
_WIRE_BODY = "src"   # the card body's key in the metadata record as Linear holds it (see _put_meta)
_MUTATION = re.compile(r"\s*(?:#[^\n]*\n\s*)*mutation\b")
# W7: what a mutation answers with (the stored form of the text it wrote); a batch alias asks for the same
_RETURNS = {"IssueCreate": "success issue { id description }", "IssueUpdate": "success issue { id description }"}
_ISSUE_ACK_RETURNS = "success issue { id title description priority state { name } team { id } }"


def is_mutation(doc: str) -> bool:
    """Decided from the operation TEXT, never from a list of names: any operation that is a mutation is one."""
    return bool(_MUTATION.match(doc or ""))


def _signature(doc: str) -> tuple[str, dict]:
    """``(root field, {variable: type})`` of a one-field operation in :data:`DOCS` (to alias it in a batch)."""
    head, _, body = doc.partition(")")
    types = dict(re.findall(r"\$(\w+):\s*([\w!\[\]]+)", head))
    return re.search(r"\{\s*(\w+)\s*\(", body).group(1), types


def _mutation_order(queued: list, *, large: bool = False) -> list:
    objects, last, commented = [], {}, set()
    for n, (op, v) in enumerate(queued):
        if op == "AttachmentCreate":
            last[(v["input"]["issueId"], v["input"]["url"])] = n
        else:
            if large and op == "CommentCreate":
                iid = v["input"]["issueId"]
                if iid not in commented:
                    # A comment may depend on a binding created in simulation. Send that full record first,
                    # even if the size limit puts the comment in the next request.
                    for key in [key for key in last if key[0] == iid]:
                        objects.append(last.pop(key))
                commented.add(iid)
            elif large and op == "IssueUpdate":
                commented.discard(v["id"])
            objects.append(n)
    return objects + sorted(last.values())


class TransportRefused(RuntimeError):
    """Refused before any write; ``code`` is the reason the caller reports as pending."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class LinearError(RuntimeError):
    """A request had no usable answer (transport failure, HTTP error, GraphQL error): the outcome is unknown."""


def linear_id(remote_id: str) -> str:
    """The caller's remote id with the version set to 4 (deterministic; Linear refuses any other version)."""
    return str(uuid.UUID(bytes=uuid.UUID(remote_id).bytes, version=4))


SECRET_PATTERN = sr.PATTERN   # a real-text field with a secret pattern or a known secret value in it
# The caps on a real_text board (title: Linear's own, as third parties quote it); a synthetic one keeps the egress caps
REAL_TEXT_MAX_BODY, REAL_TEXT_MAX_COMMENT, REAL_TEXT_MAX_TITLE = 50_000, 20_000, 512
LARGE_BODY_CHARS = 62_616
# Measured synthetic KAN envelope, not an advertised provider limit or quota guarantee.
LARGE_METADATA_BYTES, LARGE_REQUEST_BYTES = 261_077, 261_457
REQUEST_TOO_LARGE = "request_bytes_exceeded"
METADATA_TOO_LARGE = "attachment_metadata_bytes_exceeded"
COMMENT_INDEX_TOO_LARGE = "attachment_comment_index_exceeded"


def _request_size(op: str, doc: str, variables: dict) -> int:
    # Keep the preflight in the GraphQL client's JSON format. _post also checks the actual bytes.
    return len(json.dumps({"query": doc, "variables": variables, "operationName": op}).encode())


def _no_secret(field: str, value: str, released: Optional[Callable[[str, str], bool]]) -> None:
    """Refuse ``value`` unless :func:`kanban_linear_secret_release.verdict` lets it leave."""
    code = sr.verdict(value, released and (lambda: released(field, value)))
    if code:
        raise TransportRefused(f"egress:{code}:{field}")


def _project(field: str, text: Any, real_text: bool = False, *, large: bool = False,
             released: Optional[Callable[[str, str], bool]] = None) -> str:
    """The egress projection of one text field (``kanban_mirror_egress._text`` with its caps). ``real_text`` (the
    board's approval): any text within the ``REAL_TEXT_MAX_*`` caps passes unless :func:`_no_secret` refuses it (a pattern
    of the runtime's one redactor, or a known secret value; fail closed). A refusal names the field, never the value.
    ``released(field, value)``: did the operator release exactly this value (:meth:`LinearTransport._released`)."""
    caps = {"title": eg.MAX_TITLE, "body": eg.MAX_BODY, "comment": eg.MAX_COMMENT}
    value = eg.strip_origin_stamp(text) if field == "body" else text
    if field == "body" and lo.origin_led(value):   # H1: an origin: line never reaches Linear by our hand
        raise TransportRefused(lo.ORIGIN_LINE_EGRESS)
    if real_text:
        caps = {"title": REAL_TEXT_MAX_TITLE, "body": LARGE_BODY_CHARS if large else REAL_TEXT_MAX_BODY,
                "comment": REAL_TEXT_MAX_COMMENT}
        value = "" if value is None and field == "body" else value
        if not isinstance(value, str) or len(value) > caps[field] or (not value and field != "body"):
            raise TransportRefused(f"egress:{eg.FIELD_UNAPPROVED}:{field}")
        _no_secret(field, value, released)
        return value
    try:
        return eg._text(value, field, max_len=caps[field], allow_empty=field == "body")
    except eg._Deny as deny:
        raise TransportRefused(f"egress:{deny.code}:{field}") from None


def wire_text(field: str, text: Any) -> Any:
    """What :func:`_project` returns for a text it lets through, with no judgement: only ever compared with the
    receipt of what Linear already holds, never sent."""
    return (eg.strip_origin_stamp(text) or "") if field == "body" else text


def egress_refusal(rev: lo.Revision, *, texts: bool = True, real_text: bool = False, large: bool = False,
                   attribution_on: bool = False, released: Optional[Callable[[str, str], bool]] = None) -> str:
    """The egress decision for ``rev`` with no request: '' when every text and kind of it may leave, else
    ``"<kind> <key>: <code>"``. ``texts=False``: a card's title and description are not judged (Linear holds them).
    ``attribution_on`` (the board's ``comment_attribution`` approval): a comment's author and created_at are judged
    too. :meth:`LinearTransport.refusal` and ``linear-sync --dry-run`` both decide here."""
    try:
        if rev.payload.get("deleted") and rev.kind != "link":
            raise TransportRefused(f"{rev.kind}_deleted")  # cards and comments are never deleted in Linear
        st = rev.payload.get("state") or {}
        if rev.kind == "card":
            if texts:
                _project("title", st.get("title"), real_text, released=released)
                _project("body", st.get("body"), real_text, large=large, released=released)
            refused = eg.status_refusal(st.get("status"))
            if refused:
                raise TransportRefused(refused)
        elif rev.kind == "comment":
            _project("comment", st.get("body"), real_text, released=released)
            if attribution_on:
                attribution(st.get("author"), st.get("created_at"), released)
        elif rev.payload.get("deleted") is True:
            lo.removed_kind(rev.key, rev.payload)
        elif "deleted" in rev.payload or st.get("kind") not in eg.LINK_KINDS:
            raise TransportRefused("egress:link_kind_unapproved")
    except ValueError:
        return f"{rev.kind} {rev.key}: egress:invalid_link_tombstone"
    except TransportRefused as exc:
        return f"{rev.kind} {rev.key}: {exc.code}"
    return ""


def _native_egress(title: Any, description: Any, *, real_text: bool, large: bool = False) -> Optional[str]:
    """Check the full provider fields before native admission (and before any record refresh)."""
    if isinstance(description, str) and lo.origin_led(description):
        return lo.ORIGIN_LINE_EGRESS
    try:
        _project("title", title, real_text)
        _project("body", description, real_text, large=large)
    except TransportRefused as exc:
        return exc.code
    return None


def _prefix(body: Optional[str]) -> str:
    """The ``origin:`` header the projection strips from ``body`` (exact bytes), '' when none."""
    body = body or ""
    rest = eg.strip_origin_stamp(body)
    return body[:len(body) - len(rest)] if body.endswith(rest) else ""


class Unbound:
    """A board's Linear settings and credentials, tied to no connection yet. ``bind(conn)`` makes the transport on
    the connection the flush runs on (one viewer query)."""

    def __init__(self, enrollment: dict, token_source: Callable[[], str], post: Callable) -> None:
        self.enrollment, self.token_source, self.post = dict(enrollment), token_source, post

    def bind(self, conn: sqlite3.Connection, *, dry_run: bool = False) -> "LinearTransport":
        """``dry_run``: :class:`DryRunTransport` (reads go to Linear, every mutation is recorded, none is sent).
        t_eb9d3edf: the comment index format stored at enrollment must equal the configured one, checked before the
        viewer query; a drift either way refuses (reads, writes and claims all bind here)."""
        e = self.enrollment
        large, compact, split = self._large(), self._compact(), self._split()
        if conn is not None:
            stored = lo.stored_index_format(conn)
            if stored is not None and stored != lo.index_format(compact, split):
                raise TransportRefused(f"comment_index_format_mismatch: stored {stored}, configured "
                                       f"{lo.index_format(compact, split)}")
        return (DryRunTransport if dry_run else LinearTransport)(
            conn, e["team_id"], e["namespace"], self.token_source, e["workspace_id"], post=self.post,
            real_text=bool(e.get("real_text")), intake="intake_creators" in e,
            large=large, attribution=bool(e.get(settings.ATTRIBUTION_KEY)),
            verify_creator=settings.MORATORIUM_INTAKE_KEY in e, compact_index=compact, split_index=split,
            as_of=bool(e.get(settings.AS_OF_KEY)))

    def _large(self) -> bool:
        e = self.enrollment
        if settings.ENROLLMENT_PROFILE_KEY not in e:
            return False
        if (e[settings.ENROLLMENT_PROFILE_KEY] not in settings._PROFILES
                or e.get("real_text") is not True or not settings.send_deferred(e)):
            raise TransportRefused("invalid_enrollment_profile")
        return True

    def _compact(self) -> bool:
        return self._large() and self.enrollment[settings.ENROLLMENT_PROFILE_KEY] == settings.COMPACT_ENROLLMENT

    def _split(self) -> bool:
        return self._large() and self.enrollment[settings.ENROLLMENT_PROFILE_KEY] == settings.SPLIT_ENROLLMENT

    def bind_recovery(self) -> "LinearTransport":
        """Open a viewer-verified inventory reader without access to any SQLite connection. A compact board's reader
        decodes ci2 and refuses a plain index; a plain board's reader refuses ci2 (see ``_decode_reply``)."""
        e = self.enrollment
        large = self._large()
        return LinearTransport(None, e["team_id"], e["namespace"], self.token_source, e["workspace_id"], post=self.post,
                               real_text=large, large=large, compact_index=self._compact(), split_index=self._split())


def build(enrollment: dict, *, post: Callable = lc.http_post,
          token_source: Optional[Callable[[], str]] = None) -> Unbound:
    """``kanban_linear_out.linear_gate``'s transport for one board (``enrollment``: team_id, workspace_id,
    namespace). No network here. The two credentials are read through the caller's profile secret scope
    (``agent.secret_scope.get_secret_str``: a bound profile's own ``.env``, never another profile's environment);
    ``linear-sync`` reads them the same way. Missing ones raise, which the gate turns into its unavailable transport
    (cards stay pending, nothing is sent)."""
    from agent.secret_scope import get_secret_str
    from hermes_cli import kanban_mirror_sender as kms
    if token_source is None:
        cid, secret = (get_secret_str(k) for k in (kms.ENV_CLIENT_ID, kms.ENV_CLIENT_SECRET))
        if not (cid and secret):
            raise TransportRefused("credentials_missing")
        token_source = CachedToken(cid, secret, lambda: lc.mint_token_expiring(kms.LINEAR_TOKEN_URL, cid, secret))
    return Unbound(enrollment, token_source, post)


out_priority = lo.priority_bucket


def _same(linear_text: Optional[str], stored: Optional[str]) -> bool:
    return stored is not None and lo.normalize(linear_text) == lo.normalize(stored)


def comment_hash(text: Optional[str]) -> str:
    """sha256 of the normalized comment body, base64url without padding (43 chars: a record holds every comment)."""
    return _comment_digest(lo.normalize(text))


# Version 1 hashes exact projected UTF-8. Keep the key one byte and digest 43 bytes like legacy h:
# changing the entry width would shrink the measured metadata budget for heavily commented cards.
COMMENT_EXACT_V1 = "1"


def _comment_digest(text: str) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(text.encode("utf-8")).digest()).rstrip(b"=").decode("ascii")


def comment_entry(remote_id: str, body: str, attribution: Optional[tuple] = None) -> dict:
    """``attribution``: ``(author, created_at)`` from :func:`attribution` (an opted-in board only), else None."""
    entry = {"id": remote_id, COMMENT_EXACT_V1: _comment_digest(body)}
    if attribution is not None:
        entry[ATTRIBUTION_AUTHOR], entry[ATTRIBUTION_TIME] = attribution
    return entry


# t_d94d416c: a comment's stored author label and created_at, in its exact-v1 index entry only when the board owner
# set kanban.linear.boards.<slug>.comment_attribution. One-byte keys, like COMMENT_EXACT_V1, to keep entries compact.
ATTRIBUTION_AUTHOR, ATTRIBUTION_TIME = "a", "t"
ATTRIBUTION_UNAPPROVED = "attribution_unapproved"
AUTHOR_MAX = 64
CREATED_AT_MAX = 4_102_444_800   # 2100-01-01 UTC in epoch seconds: a stored created_at, never a millisecond value
# A label, not a person's address: no '@', '+', whitespace or other characters, at least one letter (no phone number).
_AUTHOR = re.compile(r"(?=[^A-Za-z]*[A-Za-z])[A-Za-z0-9][A-Za-z0-9_.:/-]{0,%d}" % (AUTHOR_MAX - 1))


def attribution(author: Any, created_at: Any, released: Optional[Callable[[str, str], bool]] = None) -> tuple:
    """The exact stored ``(author, created_at)`` of a comment as it may leave, else :class:`TransportRefused`
    (``egress:attribution_unapproved:<field>``, never the value). The privacy check is :func:`_no_secret` plus the
    label shape above; nothing is redacted or truncated.
    ``released``: as in :func:`_project`."""
    attribution_shape(author, created_at)
    _no_secret("author", author, released)
    return author, created_at


def attribution_shape(author: Any, created_at: Any) -> tuple:
    """The label and time shape alone: all a READ of a recorded entry asks. The label is in Linear already, and a
    cold host cannot tell an operator-released one (t_a8b33652) from any other; nothing is sent on this answer."""
    if not isinstance(author, str) or not _AUTHOR.fullmatch(author):
        raise TransportRefused(f"egress:{ATTRIBUTION_UNAPPROVED}:author")
    if type(created_at) is not int or not 0 < created_at <= CREATED_AT_MAX:
        raise TransportRefused(f"egress:{ATTRIBUTION_UNAPPROVED}:created_at")
    return author, created_at


def entry_attribution(entry: Any) -> Optional[tuple]:
    """The ONE strict parser of an index entry's attribution (recovery, checkpoint read-back and the upgrade all use
    it): None when the entry carries neither ``a`` nor ``t``; else both, on an exact-v1 entry, judged by
    :func:`attribution_shape` (a str label, an int created_at: an equal float or a bool never passes). Else refused."""
    if not isinstance(entry, dict):
        raise TransportRefused("comment_index_mismatch")
    if ATTRIBUTION_AUTHOR not in entry and ATTRIBUTION_TIME not in entry:
        return None
    if COMMENT_EXACT_V1 not in entry:
        raise TransportRefused("attribution_on_legacy_entry")
    return attribution_shape(entry.get(ATTRIBUTION_AUTHOR), entry.get(ATTRIBUTION_TIME))


def entry_is(entry: Any, remote_id: str, body: str, attr: Optional[tuple]) -> bool:
    """``entry`` is exactly ``comment_entry(remote_id, body, attr)``, its attribution parsed by
    :func:`entry_attribution` first (``==`` alone takes 1.7e9 for 1700000000 and True for 1)."""
    try:
        got = entry_attribution(entry)
    except TransportRefused:
        return False
    return got == attr and entry == comment_entry(remote_id, body, attr)


_LEGACY_H = re.compile(r"[A-Za-z0-9_-]{43}")


def legacy_entry(entry: Any, remote_id: str) -> bool:
    """The known legacy shape ``{"id": <this comment>, "h": <43-char digest>}``. A locator only: whether its comment
    may be upgraded is decided on the exact bytes, never on ``h``."""
    return (isinstance(entry, dict) and set(entry) == {"id", "h"} and entry["id"] == remote_id
            and isinstance(entry["h"], str) and _LEGACY_H.fullmatch(entry["h"]) is not None)


def comment_record(card: str, cid: int, remote_id: str, body: str, attr: Optional[tuple] = None) -> list:
    """The checkpoint projection of one confirmed comment; an attributed one also binds its author and created_at."""
    return ["comment", card, cid, remote_id, body, *(attr or ())]


@dataclass(frozen=True)
class NativeBlock:
    """One native ``blocks`` relation INTO the observed issue: ``blocker_id`` blocks ``blocked_id`` (the observed
    issue). Directed as Linear holds it: the relation's ``issue`` is the blocker, its ``relatedIssue`` the blocked."""
    relation_id: str
    blocker_id: str
    blocker_team_id: str
    blocked_id: str
    completed: bool = False


@dataclass(frozen=True)
class NativeObservation:
    """What :meth:`LinearTransport.observe_native` saw, nothing decided. ``complete`` False: ``reason`` names why and
    ``blocked_by`` is None; a private workflow-only read can still retain the validated state name.
    ``complete`` True: ``blocked_by`` is the full set of incoming native blocks (empty only when Linear reported
    none on a single, untruncated page)."""
    issue_id: str
    complete: bool
    reason: str = ""
    team_id: Optional[str] = None
    state_id: Optional[str] = None
    state_name: Optional[str] = None
    blocked_by: Optional[tuple] = None


@dataclass(frozen=True)
class StatusMove:
    """What :meth:`LinearTransport.status_moves` read of one held card, nothing decided."""
    state: Optional[str]    # Linear's state now
    request: Optional[str]  # that state when it is a person's to ask for (:meth:`LinearTransport._status_request`)
    sent: str               # the local status Linear was last sent
    was: str                # Linear's state before the request, as last recorded: ``sent``, or the one an issue created
                            # in Linear was taken in with
    entry: Optional[str]    # the history entry of the move to ``state``; None: not visible (yet)
    actor: Optional[str]    # its Linear user id
    automated: bool         # made by this app or by an integration


class _CheckpointReadback(dict):
    """Local-only proof alongside normal matching fields, not part of the wire payload."""

    def __init__(self, payload, record, state=None):
        super().__init__(payload)
        self.checkpoint_record, self.checkpoint_state = record, state


class LinearTransport(SplitWire, WriteBatch, RestoreArchived, DriftRead):
    def __init__(self, conn: Optional[sqlite3.Connection], team_id: str, namespace: str, token_source: Callable[[], str],
                 workspace_id: str, *, post: Callable = lc.http_post, sleep: Callable = time.sleep,
                 real_text: bool = False, intake: bool = False, large: bool = False,
                 attribution: bool = False, verify_creator: bool = False, compact_index: bool = False,
                 split_index: bool = False, as_of: bool = False) -> None:
        if not team_id:
            raise TransportRefused("team_missing: no team id configured")
        self.conn, self.team_id, self.namespace, self.token_source = conn, team_id, namespace, token_source
        self.post, self.sleep = post, sleep
        if large and not real_text:
            raise TransportRefused("large_enrollment_requires_real_text")
        if (compact_index or split_index) and not large:
            raise TransportRefused("compact_index_requires_large_enrollment")
        self.large = large
        # t_eb9d3edf: the comment index travels as ``ci2:`` (kanban_linear_comment_index) on the wire only; every
        # reader and writer above _request sees the plain dict. Off: the plain dict on the wire, as before.
        self.compact_index = compact_index
        self._init_split(split_index)
        self.real_text = real_text   # the board's real_text approval: egress judges text by caps + secret patterns
        self.as_of = as_of   # t_721ce4c3: checkpoint_as_of approved: a card's receipt covers its status and priority too
        self.attribution = attribution   # t_d94d416c: comment_attribution approval (index entries carry a/t)
        self.intake = intake   # t_4cc00b6b: the board owner set intake_creators: a person's issue is handed to inbound
        self.verify_creator = verify_creator   # t_b4f6da79: moratorium_intake approved: read the creator's app/active
        self.token: Optional[str] = None
        self.owned: set = set()  # issue ids read inside the team or created there: the only write targets
        self.secret_texts: dict = {}   # t_a8b33652: (kind, key, field) -> released | refused, this run's decisions
        self.last_refusal = ""  # why the last send raised: the caller's pending reason
        self._expect: dict = {}  # (kind, remote id) -> (payload sent, loose fields): read() waits for it
        self._states: dict = {}
        self.native_skipped: set = set()  # issue ids seen without our metadata record: not taken in
        self._pre: Optional[dict] = None   # B1: {"issue": {id: node | None}, "comment": {id: node | None}} read now
        self._collect: Optional[list] = None   # B1: mutations queued, not sent, while a batch is put together
        self._planned_comments: Optional[dict] = None  # by issue: initial wire metadata and planned index additions
        self._sim_issues: dict = {}     # issue id -> the issue as it would read after the queued writes
        self._before_update = {}
        self._sim_comments: dict = {}   # comment id -> {"id", "body", "issue"}
        viewer = self._memo("viewer", "Viewer", {}).get("viewer") or {}  # before any write is possible
        self.me, self.workspace = viewer.get("id"), (viewer.get("organization") or {}).get("id")
        if not self.me:
            raise LinearError("Viewer: no user id")
        if not workspace_id or not self.workspace or self.workspace != workspace_id:
            raise TransportRefused("workspace_mismatch: the token is not of the configured workspace")

    # --- one request -----------------------------------------------------------------------------------------
    def _memo(self, what: str, op: str, variables: dict) -> dict:
        """The reply of a read that only depends on the token (Viewer, Team), once per process and token. Only a
        clean reply that carries its object is kept: an error or a null ``viewer`` / ``team`` is read again."""
        if self.token is None:
            self.token = self.token_source()
        key = (self.post, self.token, what)
        if key not in _MEMO:
            data, err = self._call(op, variables)
            if self.token is not None and not err and data.get(what.partition(":")[0]):
                _MEMO[key] = data   # an auth failure dropped the token: nothing is kept for it
            return data
        return _MEMO[key]

    def _mutation_doc(self, op: str) -> str:
        doc = DOCS[op]
        return (doc.replace(_RETURNS[op], _ISSUE_ACK_RETURNS)
                if self.large and op in ("IssueCreate", "IssueUpdate") else doc)

    def _call(self, op: str, variables: dict) -> tuple[dict, str]:
        doc = self._mutation_doc(op)
        if is_mutation(doc):
            lc.check_team_pin(op, self._wire_variables(variables, sizing=True) if self.split_index else variables,
                              self.team_id, self.owned, ISSUE_ID_OPS)   # it walks every value: not a whole index
            if self.large:
                self._check_request_size(op, doc, variables)
            if self._collect is not None:   # a batch is being put together: simulate, queue, never send here
                data, err = self._simulate(op, variables)
                if not err:   # a write the copy refuses (an existing id) would fail the same way: not queued
                    self._collect.append((op, copy.deepcopy(variables)))
                return data, err
        else:
            served = self._served(op, variables)
            if served is not None:
                return served
        return self._request(op, doc, variables)[:2]

    @staticmethod
    def size_refused(reason: str) -> bool:
        code = reason.partition(": ")[2] or reason
        return code.startswith((REQUEST_TOO_LARGE, METADATA_TOO_LARGE, COMMENT_INDEX_TOO_LARGE))

    def _check_request_size(self, op: str, doc: str, variables: dict) -> None:
        if _request_size(op, doc, self._wire_variables(variables, sizing=True)) > LARGE_REQUEST_BYTES:
            raise TransportRefused(f"{REQUEST_TOO_LARGE}:{op} (cap {LARGE_REQUEST_BYTES})")

    def _wire_meta(self, meta: Any, sizing: bool = False) -> Any:
        """The metadata record as it goes on the wire: the comment index encoded when this board opted in. ``sizing``: a
        split record is only measured, and its index takes the room the rest leaves."""
        if (not (self.compact_index or self.split_index) or not isinstance(meta, dict) or meta.get("schema") != SCHEMA
                or "comments" not in meta):
            return meta
        index = meta["comments"]
        if self.split_index:
            if sizing or si.is_split(index):
                return {**meta, "comments": si.SIZING} if sizing else meta
            raise TransportRefused("comment_index_refused: not_split")   # only :meth:`_split_records` writes one
        if not isinstance(index, dict):
            raise TransportRefused("comment_index_refused: not_a_dict")
        try:
            return {**meta, "comments": ci.encode(index)}
        except ci.LabelLimitExceeded as exc:
            raise TransportRefused(f"{COMMENT_INDEX_TOO_LARGE} ({exc})") from None
        except ci.IndexRefused as exc:
            raise TransportRefused(f"comment_index_refused: {exc}") from None

    def _wire_variables(self, variables: dict, sizing: bool = False) -> dict:
        if not (self.compact_index or self.split_index):
            return variables
        out = dict(variables)
        for k, v in variables.items():
            if isinstance(v, dict) and "metadata" in v:
                out[k] = {**v, "metadata": self._wire_meta(v["metadata"], sizing)}
        return out

    def _check_record(self, url: str, meta: Any, encoded: Callable[[Any], bool]) -> None:
        # Never mistake an unreadable owned attachment for a missing one: repair upserts by URL.
        if (not isinstance(meta, dict) or meta.get("schema") != SCHEMA
                or not isinstance(meta.get("task_id"), str) or self._url(meta["task_id"]) != url
                or not encoded(meta.get("comments"))):
            raise TransportRefused("comment_index_refused: unsupported_compact_record")

    def _decode_reply(self, data: Any) -> None:
        """Every metadata record in a reply back to the plain index, in place; anything malformed refuses."""
        if isinstance(data, dict):
            meta = data.get("metadata")
            url = data.get("url")
            if isinstance(url, str) and url.startswith(f"{URL_ROOT}{self.namespace}/"):
                self._check_record(url, meta, ci.is_encoded)
                try:
                    meta["comments"] = ci.decode(meta["comments"])
                except ci.IndexRefused as exc:
                    raise TransportRefused(f"comment_index_refused: {exc}") from None
                return
            if "metadata" in data:
                return  # Other namespaces' metadata is opaque.
            for v in data.values():
                self._decode_reply(v)
        elif isinstance(data, list):
            for v in data:
                self._decode_reply(v)

    def _post(self, url, body, headers, timeout):
        if len(body) > LARGE_REQUEST_BYTES:
            raise TransportRefused(f"{REQUEST_TOO_LARGE} (cap {LARGE_REQUEST_BYTES})")
        return self.post(url, body, headers, timeout)

    def _request(self, op: str, doc: str, variables: dict) -> tuple[dict, str, frozenset]:
        """The one network request: ``(data, lower-cased error text, first path element of every error)``."""
        if self.verify_creator:   # t_b4f6da79: the issue node's creator (``... creator { id } state {``) only
            doc = doc.replace(_ISSUE_CREATOR, _ISSUE_CREATOR_VERIFIED)
        variables = self._wire_variables(variables)
        for _ in range(3):
            if self.token is None:
                self.token = self.token_source()
            try:
                r = lc.graphql(self._post if self.large else self.post, LINEAR_API_URL, self.token,
                               op, doc, variables, 30.0)
            except TransportRefused:
                raise
            except Exception as exc:
                raise LinearError(f"{op}: no reply ({type(exc).__name__})") from None
            if 300 <= r.status < 400:
                raise LinearError(f"{op}: redirect refused")
            if r.auth_failed:
                drop = getattr(self.token_source, "invalidate", None)
                if drop is not None:
                    drop(self.token)   # a cached token Linear refused is never used again
                self.token = None
                raise LinearError(f"{op}: auth failed")
            # A limit that names an alias is on that write alone (t_721ce4c3): the same batch again only spends more of it.
            if r.limited and not (r.data is not None and r.paths and is_mutation(doc)):
                self.sleep(lc.retry_after(r.headers, 5.0))
                continue
            if r.data is None:
                raise LinearError(f"{op}: no answer (HTTP {r.status})")
            if self.compact_index:
                self._decode_reply(r.data)
            elif self.split_index:
                self._join_reply(r.data)
            return r.data, r.error, r.paths
        raise LinearError(f"{op}: rate limited")

    # --- B1: batches -------------------------------------------------------------------------------------------
    def _served(self, op: str, variables: dict) -> Optional[tuple[dict, str]]:
        """An ``Issue`` / ``Comment`` read answered with no request: from the queued writes' copy, then from the
        last :meth:`prefetch`. None: not known here, read from Linear."""
        if op == "Issue":
            iid = variables["id"]
            if iid in self._sim_issues:
                return {"issue": copy.deepcopy(self._sim_issues[iid])}, ""
            if self._pre is not None and iid in self._pre["issue"]:
                node = self._pre["issue"][iid]
                return ({"issue": copy.deepcopy(node)}, "") if node else ({"issue": None}, "entity not found: issue")
        elif op == "Comment":
            cid = variables["id"]
            if cid in self._sim_comments:
                c = self._sim_comments[cid]
                issue = self._sim_issue(c["issue"])
                return {"comment": {"id": c["id"], "body": c["body"], "user": {"id": self.me},
                                    "issue": copy.deepcopy(issue)}}, ""
            if self._pre is not None and cid in self._pre["comment"]:
                node = self._pre["comment"][cid]
                if node is None:
                    return {"comment": None}, "entity not found: comment"
                iid = (node.get("issue") or {}).get("id")
                if iid in self._sim_issues:
                    return {"comment": {**node, "issue": copy.deepcopy(self._sim_issues[iid])}}, ""
                if iid in self._pre["issue"] and self._pre["issue"][iid] is not None:
                    return {"comment": {**node, "issue": copy.deepcopy(self._pre["issue"][iid])}}, ""
                # Do not chase an unexpected or unreadable parent with an individual request.
                return {"comment": node}, ""
        return None

    def _card_iid(self, card: str) -> Optional[str]:
        """The issue id ``card`` has or would get (its stored remote id, else the one ``_remote_id`` would store)."""
        rid = self._sent("card", key=card)
        if rid is None:
            enr = cap.enrollment(self.conn)
            if enr is None:
                return None
            rid = str(uuid.uuid5(lo._ID_NS, f"{enr.enrollment_id}:card:{card}"))
        return linear_id(rid)

    def prefetch(self, revs: list, attempt: int = 0) -> None:
        """ONE request reading every issue and comment ``revs`` touch (the card's issue, the comment and its card's
        issue, a link's child issue). Until :meth:`end_batch`, ``read`` and the sends answer from it. ``attempt``:
        the read-back's retry number (waits ``READ_DELAYS[attempt]`` first: reads lag writes)."""
        self.sleep(READ_DELAYS[min(attempt, len(READ_DELAYS) - 1)])
        issues: dict = {}
        comments: dict = {}
        for rev in revs:
            st = rev.payload.get("state") or {}
            if rev.kind == "card":
                issues[linear_id(rev.remote_id)] = None
            elif rev.kind == "comment":
                comments[linear_id(rev.remote_id)] = None
                iid = self._card_iid(st["task_id"]) if st.get("task_id") else None   # none: read on its own
                if iid:
                    issues[iid] = None
            else:
                iid = self._card_iid(rev.key.partition(">")[2])
                if iid:
                    issues[iid] = None
        if not issues and not comments:
            self._pre = {"issue": {}, "comment": {}}
            return
        data, err, _paths = self._request("ReadBatch", READ_BATCH, {
            "issues": sorted(issues), "comments": sorted(comments), "ni": max(1, len(issues)),
            "nc": max(1, len(comments))})
        got_i, got_c = data.get("issues"), data.get("comments")
        if err or not isinstance(got_i, dict) or not isinstance(got_c, dict):
            raise LinearError("ReadBatch: read failed")
        for node in got_i.get("nodes") or []:
            if isinstance(node, dict) and node.get("id") in issues:
                issues[node["id"]] = node
        for node in got_c.get("nodes") or []:
            if isinstance(node, dict) and node.get("id") in comments:
                comments[node["id"]] = node
        self._pre = {"issue": issues, "comment": comments}

    def status_moves(self, cards: dict) -> dict:
        """t_4ddd96ba: ``{card: StatusMove}`` for ``{card: issue id}``, one read per :meth:`batch_size` cards: the live
        state, our record and the newest history entry that changed the state, all from one answer. A card whose issue or
        record does not read is left out. The entry counts only when it leads to the live state: an older one says who
        made an earlier move, and Linear may show the newest late."""
        found: dict = {}
        order = sorted(cards)
        for at in range(0, len(order), self.batch_size()):
            part = order[at:at + self.batch_size()]
            data, err, _paths = self._request("StatusMoves", STATUS_MOVES,
                                              {"issues": [cards[c] for c in part], "n": len(part)})
            nodes = (data.get("issues") or {}).get("nodes")
            if err or not isinstance(nodes, list):
                raise LinearError("StatusMoves: read failed")
            by_id = {n["id"]: n for n in nodes if isinstance(n, dict) and n.get("id")}
            for card in part:
                node, local = by_id.get(cards[card]), cap._state(self.conn, "card", card)
                try:
                    meta = self._card_record(self._scoped(node), card) if node and local else None
                except TransportRefused:
                    continue   # moved out of the team
                if meta is None:
                    continue
                state = node.get("state") or {}
                entries = [h for h in (node.get("history") or {}).get("nodes") or []
                           if isinstance(h, dict) and h.get("toStateId")]
                last = max(entries, key=lambda h: h.get("createdAt") or "", default={})
                seen = bool(last.get("id")) and "botActor" in last and last["toStateId"] == state.get("id")
                ack = self._issue_ack(node["id"])   # our state write landed and the record did not
                sent = ack[2].lower() if ack and "stateId" in ack[4].split() else meta["card"]["status"]
                kept = meta.get("native_kept") if meta.get("native") == node["id"] else None
                found[card] = StatusMove(
                    state=state.get("name"), request=self._status_request(node, meta, local["status"]), sent=sent,
                    was=str((kept or {}).get("status", sent)).lower(),
                    entry=str(last["id"]) if seen else None,
                    actor=last.get("actorId") if seen else None,
                    automated=seen and (last["botActor"] is not None or last.get("actorId") == self.me))
        return found

    def end_batch(self) -> None:
        """Reads go to Linear again."""
        self._pre = None

    def batch_size(self) -> int:
        return SPLIT_BATCH if self.split_index else BATCH

    @staticmethod
    def read_attempts() -> int:
        """How many read-back requests a batch makes at most while a revision still differs (reads lag writes)."""
        return len(READ_DELAYS)

    def send_batch(self, revs: list) -> tuple[dict, bool]:
        """Queue object writes, then verify comments against the provider before queuing index writes.

        Both phases use byte-bounded batches on large boards. A failed or uncertain chunk stops its phase;
        a subsequent read can still prove individual writes landed. Return per-revision failures and whether
        a reply named an alias or request-wide error. The caller's final readback confirms delivery.
        """
        self._collect, self._sim_issues, self._sim_comments = [], {}, {}
        self._planned_comments = {}
        try:
            failed, owners = self._collect_revisions(revs)
            queued = self._collect
            comments = [i for i, rev in enumerate(revs) if rev.kind == "comment" and i not in failed]
            # Expect the entire first-phase record, including carried comments and the last queued link/card write.
            expected_meta = {iid: baseline for iid, (baseline, _) in self._planned_comments.items()}
            for op, variables in queued:
                if op == "AttachmentCreate" and variables["input"]["issueId"] in expected_meta:
                    expected_meta[variables["input"]["issueId"]] = variables["input"]["metadata"]
        finally:
            self._planned_comments = None
            self._collect, self._sim_issues, self._sim_comments = None, {}, {}
        uncertain = None
        try:
            alias_error = self._write_batch(revs, failed, owners, queued)
        except LinearError as exc:
            if not comments:
                raise
            # A lost create reply is not evidence either way. Only the fresh read below can authorize an index.
            uncertain, alias_error = exc, False
        if comments:
            if queued or self._pre is None:
                self.prefetch([revs[i] for i in comments])
            self._collect, self._sim_issues, self._sim_comments = [], {}, {}
            try:
                owners = []
                for i in comments:
                    start = len(self._collect)
                    try:
                        self._publish_comment(revs[i], expected_meta)
                    except TransportRefused as exc:
                        failed.setdefault(i, f"comment {revs[i].key}: {exc.code}")
                    owners.extend([i] * (len(self._collect) - start))
                queued = self._collect
            finally:
                self._collect, self._sim_issues, self._sim_comments = None, {}, {}
            try:
                alias_error = self._write_batch(revs, failed, owners, queued) or alias_error
            except LinearError as exc:
                uncertain = exc
        if uncertain is not None:
            raise uncertain  # final readback can still confirm every visible success
        return failed, alias_error

    def _collect_revisions(self, revs: list) -> tuple[dict, list]:
        failed, owners, self.turned_away = {}, [], set()
        for i, rev in enumerate(revs):
            start = len(self._collect)
            owned = self.owned.copy() if self.large else None
            self.last_refusal = ""
            try:
                if not self._written(rev):
                    self.send(rev)
            except Exception as exc:
                failed[i] = self.last_refusal or f"{type(exc).__name__}: {exc}"
                if self.large:
                    # A revision may have simulated an issue/comment before its attachment was refused.
                    # Discard its entire write set and reconstitute only the prior successful simulation.
                    self.owned = owned
                    self._expect.pop((rev.kind, rev.remote_id), None)
                    if len(self._collect) > start:
                        del self._collect[start:]
                        self._sim_issues, self._sim_comments = {}, {}
                        for op, variables in self._collect:
                            self._simulate(op, variables)
                self._note_turned_away(i, rev, exc, start)
            owners += [i] * (len(self._collect) - start)
        return failed, owners

    def _write_requests(self, queued: list, order: list):
        doc, variables, aliases = self._batch_document(queued, order)
        if not self.large or _request_size("WriteBatch", doc, self._wire_variables(variables)) <= LARGE_REQUEST_BYTES:
            yield "WriteBatch", doc, variables, aliases
        elif len(order) == 1:
            # Aliasing itself adds bytes. Each unaliased operation passed preflight before simulation.
            n = order[0]
            op, variables = queued[n]
            yield op, self._mutation_doc(op), variables, {_signature(DOCS[op])[0]: n}
        else:
            mid = len(order) // 2
            yield from self._write_requests(queued, order[:mid])
            yield from self._write_requests(queued, order[mid:])

    def _batch_document(self, queued: list, order: list) -> tuple[str, dict, dict]:
        heads, fields, variables, alias_of = [], [], {}, {}
        for a, n in enumerate(order):
            op, v = queued[n]
            field, types = _signature(DOCS[op])
            args = ", ".join(f"{k}: $m{a}_{k}" for k in types)
            returns = (_ISSUE_ACK_RETURNS if self.large and op in ("IssueCreate", "IssueUpdate")
                       else _RETURNS.get(op, "success"))
            fields.append(f"m{a}: {field}({args}) {{ {returns} }}")
            heads += [f"$m{a}_{k}: {t}" for k, t in types.items()]
            variables.update({f"m{a}_{k}": v[k] for k in types})
            alias_of[f"m{a}"] = n
        return f"mutation WriteBatch({', '.join(heads)}) {{ " + " ".join(fields) + " }", variables, alias_of

    def _written(self, rev: lo.Revision) -> bool:
        """An earlier revision of this batch already wrote ``rev`` as it is (a link's implicit create of its child's
        issue from the child's current state): nothing more to send, its read-back confirms it."""
        if rev.kind != "card" or linear_id(rev.remote_id) not in self._sim_issues:
            return False
        self._expect[(rev.kind, rev.remote_id)] = want = (rev.payload, lo._loose(self.conn, rev))
        return lo._matches(self._read_once(rev.kind, rev.remote_id), *want)

    def _sim_issue(self, iid: str) -> Optional[dict]:
        if iid not in self._sim_issues:
            issue = self._call("Issue", {"id": iid})[0].get("issue")
            if issue is None:
                return None
            self._sim_issues[iid] = copy.deepcopy(issue)
        return self._sim_issues[iid]

    def _state_name(self, state_id: Any) -> Optional[str]:
        return next((name for name, sid in self._states.items() if sid == state_id), None)

    def _simulate(self, op: str, v: dict) -> tuple[dict, str]:
        """What a mutation would leave, kept in the copy the next reads of this batch answer from."""
        sim = getattr(self, f"_sim_{op}", None)
        if sim is None:   # a mutation this copy does not model: queued as is, judged only by the read-back
            return {_signature(DOCS[op])[0]: {"success": True}}, ""
        return sim(v)

    def _sim_IssueCreate(self, v: dict) -> tuple[dict, str]:
        inp = v["input"]
        if self._sim_issue(inp["id"]) is not None:
            return {"issueCreate": None}, "conflict on insert of issue"
        self._sim_issues[inp["id"]] = {
            "id": inp["id"], "title": inp["title"], "description": inp["description"], "priority": inp["priority"],
            "state": {"name": self._state_name(inp["stateId"])}, "team": {"id": inp["teamId"]},
            "creator": {"id": self.me}, "updatedAt": "",
            "attachments": {"nodes": [], "pageInfo": {"hasNextPage": False}}}
        return {"issueCreate": {"success": True}}, ""

    def _sim_IssueUpdate(self, v: dict) -> tuple[dict, str]:
        issue = self._sim_issue(v["id"])
        if issue is None:
            return {"issueUpdate": None}, "entity not found: issue"
        for k, x in v["input"].items():
            issue.update({"state": {"name": self._state_name(x)}} if k == "stateId" else {k: x})
        return {"issueUpdate": {"success": True}}, ""

    def _sim_CommentCreate(self, v: dict) -> tuple[dict, str]:
        inp = v["input"]
        if inp["id"] in self._sim_comments or self._call("Comment", {"id": inp["id"]})[0].get("comment"):
            return {"commentCreate": None}, "entity already exists"
        self._sim_comments[inp["id"]] = {"id": inp["id"], "body": inp["body"], "issue": inp["issueId"]}
        return {"commentCreate": {"success": True}}, ""

    def _sim_AttachmentCreate(self, v: dict) -> tuple[dict, str]:
        inp = v["input"]
        issue = self._sim_issue(inp["issueId"])
        if issue is None:
            return {"attachmentCreate": None}, "entity not found: issue"
        attachments = issue.get("attachments") or {}
        nodes = [n for n in (attachments.get("nodes") or []) if n.get("url") != inp["url"]]
        nodes.append({"id": f"pending:{inp['url']}", "url": inp["url"], "creator": {"id": self.me},
                      "metadata": copy.deepcopy(inp["metadata"])})
        issue["attachments"] = {**attachments, "nodes": nodes}
        return {"attachmentCreate": {"success": True}}, ""

    def _mutate(self, op: str, variables: dict) -> bool:
        """True = applied now, False = the id already exists (an earlier create landed). Anything else raises."""
        data, err = self._call(op, variables)
        if any(d in err for d in _DUPLICATE):
            return False
        reply = next(iter(data.values()), None) or {}
        if err or not reply.get("success"):
            raise LinearError(f"{op}: not applied")
        if self._collect is None:   # a real reply (a batch being put together answers from its copy: never kept)
            self._keep_stored(op, variables, reply)
        return True

    # --- W7: Linear's stored form of our own write ---------------------------------------------------------------
    @staticmethod
    def _exact(text: Optional[str]) -> str:
        """The stored side of a W7 row: sha256 of the exact text Linear returned, never normalized (``normalize``
        folds a person's ``+ `` to ``- `` edit, so a normalized stored hash would take that edit as ours)."""
        return hashlib.sha256((text or "").encode("utf-8")).hexdigest()

    def _keep_stored(self, op: str, variables: dict, reply: Any) -> None:
        """Record what Linear stored for the text a mutation carried: ``(sent hash, stored hash)`` per Linear object,
        from that mutation's own reply. Only a reply of a successful create/update that CARRIED the text and names
        the object written: an update without a description answers whatever Linear holds (a person's text, maybe),
        which is never taken as the stored form of ours."""
        if not isinstance(reply, dict) or not reply.get("success"):
            return
        inp = variables.get("input") or {}
        if self.large and op in ("IssueCreate", "IssueUpdate"):
            oid = inp.get("id") if op == "IssueCreate" else variables.get("id")
            node = reply.get("issue")
            if oid and isinstance(node, dict) and node.get("id") == oid and (node.get("team") or {}).get("id") == self.team_id:
                acknowledged = self._issue_tuple(node)
                if acknowledged is not None and op == "IssueUpdate":
                    before = self._before_update.get(oid)
                    if before is None:
                        raise TransportRefused("missing_update_baseline")
                    # An omitted field is never ours. A concurrent edit must still differ at readback.
                    acknowledged = tuple(new if field in inp else old for field, new, old in zip(
                        ("title", "description", "stateId", "priority"), acknowledged, before))
                if acknowledged is not None:
                    with lo._txn(self.conn):
                        self.conn.execute(lo.ISSUE_ACK_SCHEMA)
                        prior = lo.issue_ack(self.conn, oid)
                        written = set(prior[4].split()) if prior else set()
                        written.update(set(inp) & {"title", "description", "stateId", "priority"})
                        self.conn.execute("INSERT OR REPLACE INTO kanban_linear_out_issue_ack VALUES (?, ?, ?, ?, ?, ?)",
                                          (oid, *acknowledged, " ".join(sorted(written))))
                        if "description" in inp:
                            self._save_stored("card", oid, self._exact(inp["description"]), acknowledged[1])
                    return
        if op in ("IssueCreate", "IssueUpdate") and "description" in inp:
            kind, oid, sent, node, field = ("card", inp.get("id") if op == "IssueCreate" else variables.get("id"),
                                            inp["description"], reply.get("issue"), "description")
        else:
            return
        if not oid or not isinstance(node, dict) or node.get("id") != oid or not isinstance(node.get(field), str):
            return
        with lo._txn(self.conn):
            self._save_stored(kind, oid, self._exact(sent), self._exact(node[field]))

    def _save_stored(self, kind: str, oid: str, sent: str, stored: str) -> None:
        self.conn.execute(lo.STORED_SCHEMA)   # a board enrolled before W7 gets the table on first use
        self.conn.execute("INSERT OR REPLACE INTO kanban_linear_out_stored (kind, linear_id, sent_hash, "
                          "stored_hash) VALUES (?, ?, ?, ?)", (kind, oid, sent, stored))

    def _issue_tuple(self, node: dict) -> Optional[tuple]:
        status, priority = self._native_values(node)
        title, body = node.get("title"), node.get("description")
        if (isinstance(title, str) and isinstance(body, str) and isinstance(status, str)
                and type(priority) is int and priority in _PRIORITY_IN):
            return self._exact(title), self._exact(body), status, priority
        return None

    def _issue_ack(self, iid: str):
        if not self.large or iid in self._sim_issues:
            return None
        return lo.issue_ack(self.conn, iid)

    def _stored_is(self, kind: str, oid: Optional[str], sent_hash: str, live_text: Optional[str]) -> bool:
        """The stored-form row of ``oid`` says Linear returned exactly ``live_text`` for our write of ``sent_hash``."""
        live_hash = self._exact(live_text)
        try:
            row = self.conn.execute("SELECT sent_hash, stored_hash FROM kanban_linear_out_stored WHERE kind = ? "
                                    "AND linear_id = ?", (kind, oid)).fetchone()
        except sqlite3.OperationalError:
            return False   # no table (a board enrolled before W7): nothing stored yet
        return row is not None and (row[0], row[1]) == (sent_hash, live_hash)

    def _ours(self, kind: str, oid: Optional[str], linear_text: Optional[str], sent: Optional[str]) -> bool:
        """Linear's text of object ``oid`` is our write of ``sent``: equal to it (text Linear keeps as sent), or equal
        to the form Linear returned when we wrote exactly ``sent`` there. Anything else is not ours. Exact (H1
        property 4): a person's edit that :func:`normalize` folds away (``+ `` to ``- ``) is not ours."""
        if sent is None:
            return False
        return linear_text == sent or self._stored_is(kind, oid, self._exact(sent), linear_text)

    def _scoped(self, node: dict) -> dict:
        """Any issue node a reply carries: refused unless its team id equals the pinned team (missing never matches)."""
        team = (node.get("team") or {}).get("id") if isinstance(node, dict) else None
        if not team or team != self.team_id:
            raise TransportRefused("team_pin:issue_outside_team")
        return node

    def _issue(self, issue_id: str) -> Optional[dict]:
        """The issue inside the team, None when not found. Outside the team: refused (and never owned)."""
        data, err = self._call("Issue", {"id": issue_id})
        issue = data.get("issue")
        if issue is None:
            if err and "not found" not in err:
                raise LinearError("Issue: read failed")
            return None
        self.owned.add(self._scoped(issue)["id"])
        return issue

    def setup(self, data: Optional[dict] = None) -> None:
        """Resolve the team's workflow states (once). ``data``: a clean reply that carries ``team`` already (B2: the
        first inbound page, :data:`ISSUES_WITH_TEAM`), kept as the Team reply; no request is made for it."""
        if not self._states:
            if data is not None and data.get("team") and self.token is not None:
                _MEMO.setdefault((self.post, self.token, f"team:{self.team_id}"), {"team": data["team"]})
            team = (data if data is not None else self._memo(f"team:{self.team_id}", "Team", {"id": self.team_id})
                    ).get("team") or {}
            self._states = {s["name"]: s["id"] for s in ((team.get("states") or {}).get("nodes") or [])}
            if not self._states:
                raise LinearError("Team: pinned team not readable")

    # --- the metadata record --------------------------------------------------------------------------------
    def _url(self, card: str) -> str:
        return f"{URL_ROOT}{self.namespace}/{card}"

    @staticmethod
    def _complete_attachments(issue: dict) -> bool:
        att = issue.get("attachments")
        nodes = att.get("nodes") if isinstance(att, dict) else None
        info = att.get("pageInfo") if isinstance(att, dict) else None
        return (isinstance(nodes, list) and isinstance(info, dict) and info.get("hasNextPage") is False
                and all(isinstance(a, dict) and isinstance(a.get("url"), str) and a["url"]
                        and "metadata" in a for a in nodes))

    @staticmethod
    def _foreign_record(issue: dict) -> bool:
        """Only after proving the attachment listing complete: a record of any namespace rules out native intake."""
        return any(a["url"].startswith(URL_ROOT) or (isinstance(a["metadata"], dict)
                   and a["metadata"].get("schema") == SCHEMA) for a in issue["attachments"]["nodes"])

    @staticmethod
    def _native_values(issue: dict) -> tuple:
        state = issue.get("state")
        return (state.get("name") if isinstance(state, dict) else None, issue.get("priority"))

    def _meta(self, issue: Optional[dict]) -> Optional[dict]:
        att = (issue or {}).get("attachments")
        nodes = att.get("nodes") if isinstance(att, dict) else None
        for node in nodes if isinstance(nodes, list) else ():
            if not isinstance(node, dict):
                continue
            meta = node.get("metadata")
            if (isinstance(meta, dict) and meta.get("schema") == SCHEMA
                    and node.get("url") == self._url(str(meta.get("task_id")))):
                card = meta.get("card")
                if isinstance(card, dict) and _WIRE_BODY in card:   # the record's own name for the card body
                    meta = {**meta, "card": {**{k: v for k, v in card.items() if k != _WIRE_BODY},
                                             "body": card[_WIRE_BODY]}}
                return meta
        return None

    def _verify_link_source(self, issue: dict, child: str) -> None:
        """A link record must be on its own scoped, app-authored attachment, uniquely visible."""
        if not self._complete_attachments(issue):
            raise TransportRefused("link_attachment_unproven")
        prefix = f"{URL_ROOT}{self.namespace}/"
        nodes = [n for n in issue["attachments"]["nodes"] if n["url"].startswith(prefix)]
        if len(nodes) != 1 or nodes[0]["url"] != self._url(child):
            raise TransportRefused("link_attachment_unproven")
        node = nodes[0]
        raw = node.get("metadata")
        if (not isinstance(node.get("creator"), dict) or node["creator"].get("id") != self.me
                or not isinstance(raw, dict) or raw.get("schema") != SCHEMA or raw.get("task_id") != child
                or not isinstance(raw.get("links"), dict)
                or ((issue.get("creator") or {}).get("id") != self.me and raw.get("native") != issue["id"])):
            raise TransportRefused("link_attachment_unproven")

    @staticmethod
    def _link_kind(key: str, record: Any) -> Optional[str]:
        """Validate a complete remote record before echoing or replacing it."""
        if isinstance(record, dict) and "deleted" in record:
            try:
                return lo.removed_kind(key, record)
            except ValueError as exc:
                raise TransportRefused("invalid_link_tombstone") from exc
        parent, _, child = key.partition(">")
        state = record.get("state") if isinstance(record, dict) else None
        kind = state.get("kind") if isinstance(state, dict) else None
        if not (isinstance(kind, str) and kind in eg.LINK_KINDS
                and record == lo._payload("link", key, {"kind": kind, "parent_id": parent, "child_id": child})):
            raise TransportRefused("invalid_link_state")
        return kind

    def _writable_meta(self, issue: Optional[dict]) -> Optional[dict]:
        """Withhold excluded endpoints and retire mapped links to purged parents without copying a live edge."""
        meta = self._meta(issue)
        if meta and meta.get("links"):
            child = meta.get("task_id")
            self._verify_link_source(issue, child)
            # Don't mutate the pre-read (or the fake provider's response) when repairing a record.
            meta = {**meta, "links": dict(meta["links"])}
            for key, record in meta["links"].items():
                parent, sep, dest = key.partition(">")
                if not sep or dest != child or parent == child:
                    raise TransportRefused("invalid_link_key")
                kind = self._link_kind(key, record)
                if not lo.link_scope(self.conn, key):
                    continue
                if lo.link_scope(self.conn, key, allow_removed=True):
                    raise TransportRefused("attachment_has_out_of_scope_links")
                if record.get("deleted") is True:
                    continue   # never rewrite an existing tombstone on an unrelated update
                prior = lo.pending_removed_kind(self.conn, key)
                if prior is not None and kind != prior and not lo.matches_confirmed_link(self.conn, key, record):
                    raise TransportRefused("link_removal_kind_conflict")
                removal = lo._payload("link", key, None)
                if prior is not None:
                    removal["removed_kind"] = prior
                meta["links"][key] = removal
        return meta

    def _put_meta(self, issue_id: str, card: str, meta: dict, *, check_only: bool = False) -> None:
        """Linear rewrites any metadata value under a key named ``body`` as Markdown (measured 2026-12-18: at every
        depth, and no other key), so the card's exact body travels as ``src``. :meth:`_meta` reads it back as ``body``;
        a record written before this keeps its (rewritten) ``body`` and reads as text that is not ours."""
        c = meta.get("card")
        for f in ("title", "body", _WIRE_BODY) if self.real_text and isinstance(c, dict) else ():
            # t_a8b33652: a comment or link write sends the card's recorded text again; a value in it may be known by
            # now, or have been and left the store since
            code = isinstance(c.get(f), str) and (
                sr.PATTERN if sr.known(self.conn, lo.text_hash(c[f])) else sr.verdict(c[f], lambda: True))
            if code:
                field = "title" if f == "title" else "body"
                if code == sr.PATTERN:   # a known value: barred for good, as stored here and as recorded there
                    local = lo._text_values(cap._state(self.conn, "card", card) or {})
                    sr.note_refused(self.conn, self._unwire(card, local, field, c[f]), c[f])
                raise TransportRefused(f"egress:{code}:{field}")
        if isinstance(c, dict) and "body" in c:
            meta = {**meta, "card": {**{k: v for k, v in c.items() if k != "body"}, _WIRE_BODY: c["body"]}}
        if self.split_index:
            meta = {**meta, "comments": si.Index(meta.get("comments", {}))}
        if self.large:
            if len(json.dumps(self._wire_meta(meta, sizing=True)).encode()) > LARGE_METADATA_BYTES:
                raise TransportRefused(f"{METADATA_TOO_LARGE} (cap {LARGE_METADATA_BYTES})")
        variables = {"input": {"issueId": issue_id, "url": self._url(card),
                               "title": "kanban card", "metadata": meta}}
        if check_only:
            if self.large:
                self._check_request_size("AttachmentCreate", DOCS["AttachmentCreate"], variables)
        elif self.split_index and self._collect is None:
            self._put_split(variables)
        else:
            self._mutate("AttachmentCreate", variables)

    def _sent(self, kind: str, key: Optional[str] = None, rid: Optional[str] = None) -> Optional[str]:
        """``kanban_linear_out_sent`` lookup: the remote id of (kind, key), or the key of (kind, remote id)."""
        row = self.conn.execute(
            "SELECT remote_id FROM kanban_linear_out_sent WHERE kind = ? AND key = ?" if rid is None else
            "SELECT key FROM kanban_linear_out_sent WHERE kind = ? AND remote_id = ?", (kind, key or rid)).fetchone()
        return str(row[0]) if row else None

    # --- t_4cc00b6b: a card taken in from a person's issue ----------------------------------------------------
    def _native_issue(self, card: str) -> Optional[str]:
        """The person's issue ``card`` was taken in from (native intake), when its live receipt in this team names
        it and the card's remote id IS that issue; else None (every other card)."""
        if not self.conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'linear_intake_receipts'").fetchone():
            return None
        row = self.conn.execute(
            "SELECT issue_id FROM linear_intake_receipts WHERE task_id = ? AND workspace_id = ? AND team_id = ? "
            "AND purged_at IS NULL", (card, self.workspace, self.team_id)).fetchone()
        if row is None or self._sent("card", key=card) != row[0]:
            return None
        return str(row[0])

    def _native_text(self, card: str) -> Optional[tuple]:
        """The exact staged fields and original provider text, reconstructed from this card's receipt."""
        iid = self._native_issue(card)
        if iid is None:
            return None
        receipt = self.conn.execute(
            "SELECT enrollment_id FROM linear_intake_receipts WHERE task_id = ? AND workspace_id = ? "
            "AND team_id = ? AND issue_id = ? AND purged_at IS NULL", (card, self.workspace, self.team_id, iid)
        ).fetchone()
        if receipt is None:
            raise TransportRefused("native_receipt_missing")
        enr = intake.Enrollment(receipt[0], self.workspace, self.team_id)
        original = intake.original_text(self.conn, enr, iid)
        if original is None:
            return None
        event = intake.IssueCreated(self.workspace, self.team_id, iid, *original)
        return (intake._title(event), intake._body(enr, event, iid)), original

    def _wire(self, card: str, title: Any, body: Any) -> tuple:
        """Decode only the exact receipt-bound staged values, not strings that resemble the encoding."""
        bound = self._native_text(card)
        if bound is None:
            return title, body
        (staged_title, staged_body), (plain_title, plain_body) = bound
        head, rest = lo.split_body(body)
        return (plain_title if title == staged_title else title,
                head + plain_body if rest == staged_body else body)

    def _unwire(self, card: str, local: dict, field: str, value: Any) -> Any:
        """Map the receipt's original provider text back only while its encoding is the local/confirmed value."""
        bound = self._native_text(card)
        if bound is None:
            return value
        encoded, plain = bound
        i = 0 if field == "title" else 1
        head = "" if field == "title" else _prefix(local.get("body"))
        confirmed = lo.confirmed_guard(self.conn, card, field)
        if value == head + plain[i] and (local.get(field) == head + encoded[i]
                                       or confirmed == lo.text_hash(encoded[i])):
            return head + encoded[i]
        return value

    def _card_record(self, issue: dict, task: Optional[str]) -> Optional[dict]:
        """A scoped binding needs the card entry, not just an index with a matching schema/URL."""
        meta = self._meta(issue)
        card = (meta or {}).get("card")
        if (task is None or issue.get("id") != self._card_iid(task) or not isinstance(card, dict)
                or meta.get("task_id") != task or card.get("id") != task
                or ("native" in meta and meta["native"] != issue["id"])
                or not isinstance(card.get("title"), str) or not isinstance(card.get("body"), str)
                or card.get("status") not in eg.STATUSES or type(card.get("priority")) is not int
                or any(not isinstance(meta.get(k), dict) for k in ("comments", "links"))):
            return None
        return meta

    def pending_issue_ack(self, card: str) -> bool:
        iid = self._card_iid(card) if self.large else None
        return iid is not None and lo.issue_ack(self.conn, iid) is not None

    def _require_card_record(self, issue: dict, task: str) -> None:
        if self.large and (self._card_record(issue, task) is None or self._issue_ack(issue["id"]) is not None):
            raise TransportRefused(f"card_record_unverified:{task}")

    def _card_issue(self, card: str) -> dict:
        """The issue of ``card``. A card not in Linear is sent first from its current local state (a comment or link
        can be older than the card's newest revision; flush sends oldest first and would wait forever). A reserved id
        whose issue reads absent is created under that same id, create-only: an existing issue is never updated here."""
        if not lo.included(self.conn, card):   # P2: an excluded card is not read or updated here, even with a saved id
            raise TransportRefused(f"card_excluded:{card}")
        rid = self._sent("card", key=card)
        issue = self._read_retry(lambda: self._issue(linear_id(rid))) if rid is not None else None
        if issue is not None:
            if self._meta(issue) is None and self._native_issue(card) == issue["id"]:
                # t_4cc00b6b: a comment or link waits for the intaken card's own record (a record without the card
                # would make the next card send an update over the person's text)
                raise TransportRefused(f"native_card_unsent:{card}")
            self._require_card_record(issue, card)
            return issue
        if (state := cap._state(self.conn, "card", card)) is None:
            raise TransportRefused(f"card_missing:{card}")
        rid = rid or lo._remote_id(self.conn, cap.enrollment(self.conn).enrollment_id, "card", card)
        rev = lo.Revision("card", card, 0, rid, lo._payload("card", card, state))
        if refused := lo._refusal(self.conn, self, rev):   # E1: the board's remembered refusals hold here too
            raise TransportRefused(refused.partition(": ")[2])
        lo.note_first_send(self.conn, rev)
        self._send_card(rev)
        issue = self._read_retry(lambda: self._issue(linear_id(rid)))
        if issue is None:
            raise LinearError(f"card {card}: issue not readable yet")
        self._require_card_record(issue, card)
        return issue

    # --- kanban_linear_out.Transport -------------------------------------------------------------------------
    def refusal(self, rev: lo.Revision, *, texts: bool = True) -> str:
        """The egress decision for ``rev`` with no request (W6 F1): '' when every text and kind of it may leave, else
        the pending reason (also kept in ``last_refusal``). ``kanban_linear_out.flush`` asks it before any read or
        send of the revision. ``texts=False``: a card's title and description are not judged (Linear holds them)."""
        self.last_refusal = egress_refusal(self._wired(rev), texts=texts, real_text=self.real_text, large=self.large,
                                           attribution_on=self.attribution, released=self._released(rev.kind, rev.key))
        if not self.last_refusal:
            if rev.kind == "link":
                reason = lo.link_scope(self.conn, rev.key, allow_removed=rev.payload.get("deleted") is True)
            else:
                card = rev.key if rev.kind == "card" else rev.payload["state"]["task_id"]
                reason = "" if lo.included(self.conn, card) else "card_excluded"
            if reason:
                self.last_refusal = f"{rev.kind} {rev.key}: {reason}"
        return self.last_refusal

    def refused_texts(self, kind: str, key: str, state: dict, pending: bool) -> list:
        """t_21816ec3: every text of the card or comment ``key`` a send refuses, ``[(field, code, hash)]``: the field as
        ``linear-release-secret --field`` names it, the code without that field, the sha256 of the local text. The
        answer of ``kanban_linear_out._refusal`` (its memory of refused texts included) and of :meth:`_send_card`, but
        of every field and with no write, so the checkpoint can ask inside its own transaction. ``pending``: the key
        itself is unsent. A card's record carries its texts again, so they are judged also when only its priority
        changed; for a card with nothing unsent only a remembered refusal still counts.
        Raises :class:`TransportRefused` when the secret stores cannot be read: that says nothing about a text."""
        released = self._released(kind, key)
        if kind == "card":
            local = lo._text_values({f: state.get(f) for f in lo.TEXT_FIELDS})
            wire = dict(zip(lo.TEXT_FIELDS, self._wire(key, state.get("title"), state.get("body"))))
            judged = tuple(local) if pending else ()
        else:
            local = wire = {"comment": state.get("body"), "author": state.get("author"),
                            "created_at": state.get("created_at")}
            judged = tuple(local) if self.attribution else ("comment",)
        out = []
        for field, text in local.items():
            digest = lo.text_hash(text if text is None or isinstance(text, str) else str(text))
            code = ""
            try:
                if field == "created_at":
                    if field in judged:
                        attribution_shape("a", text)
                elif text and sr.known(self.conn, digest):
                    code = f"egress:{SECRET_PATTERN}"
                elif field in judged:
                    if field == "author":
                        attribution(text, 1, released)
                    else:
                        _project(field, wire[field], self.real_text, large=self.large, released=released)
                elif text and lo.remembered_secret(self.conn, kind, key, field, digest):
                    _no_secret(field, wire_text(field, wire[field]), released)
            except TransportRefused as exc:
                if f":{sr.UNREADABLE}:" in exc.code:
                    raise
                code = exc.code.rpartition(":")[0]
            if code:
                out.append((field if kind == "card" else f"{field}:{key}", code, digest))
        return out

    def _released(self, kind: str, key: str) -> Callable[[str, str], bool]:
        """t_a8b33652: ``(field, value) -> bool`` for the key's texts, asked only about a value the redactor would
        change: True when the operator released exactly that value and no secret store knows any part of it."""
        def ask(field: str, value: str) -> bool:
            ok = sr.released(self.conn, kind, key, field, value)
            if ok:
                self.secret_texts[(kind, key, field)] = sr.RELEASED
            return ok
        return ask

    def _wired(self, rev: lo.Revision) -> lo.Revision:
        """``rev`` with a card's title and body in their Linear form (:meth:`_wire`): what egress judges."""
        st = rev.payload.get("state") if rev.kind == "card" else None
        if not isinstance(st, dict) or self._native_issue(rev.key) is None:
            return rev
        title, body = self._wire(rev.key, st.get("title"), st.get("body"))
        return lo.Revision(rev.kind, rev.key, rev.generation, rev.remote_id,
                           {**rev.payload, "state": {**st, "title": title, "body": body}})

    def send(self, rev: lo.Revision) -> None:
        if self.large and self._collect is None:
            try:
                failed, alias_error = self.send_batch([rev])
            finally:
                self.end_batch()
            if failed or alias_error:
                self.last_refusal = failed.get(0, "mutation not applied")
                raise LinearError(self.last_refusal)
            return
        if self.refusal(rev):
            raise TransportRefused(self.last_refusal.partition(": ")[2])   # nothing sent, no read-back expected
        self._expect[(rev.kind, rev.remote_id)] = (rev.payload, lo._loose(self.conn, rev))
        try:
            {"card": self._send_card, "comment": self._send_comment, "link": self._send_link}[rev.kind](rev)
        except TransportRefused as exc:
            self.last_refusal = f"{rev.kind} {rev.key}: {exc.code}"
            raise
        except (LinearError, lc.TeamPinViolation) as exc:
            self.last_refusal = f"{rev.kind} {rev.key}: {type(exc).__name__}: {exc}"
            raise

    def _status_request(self, issue, meta, local):
        """A native state off both the last projection and the local target is a request."""
        live = self._native_values(issue)[0]
        prior = (meta.get("card") or {}).get("status")
        # Native intake retains the person's workflow: the state it was taken in with is no request, a later one is.
        # The claim door still requires the actual state to match local execution.
        kept = meta.get("native_kept") if meta.get("native") == issue.get("id") else None
        baseline = (kept or {}).get("status", str(prior).capitalize())
        if not isinstance(live, str) or not live.strip():
            return "unknown"
        if live in (baseline, str(local).capitalize()):
            return None
        ack = self._issue_ack(issue["id"]) if self.large else None
        if ack and "stateId" in ack[4].split() and live == ack[2]:
            return None  # our own prior split write, before attachment publication
        return live

    def _send_card(self, rev: lo.Revision) -> None:
        st = rev.payload["state"]
        wt, wb = self._wire(rev.key, st["title"], st["body"])
        released = self._released("card", rev.key)
        title = _project("title", wt, self.real_text, released=released)
        body = _project("body", wb, self.real_text, large=self.large, released=released)
        refused = eg.status_refusal(st["status"])
        if refused:
            raise TransportRefused(refused)
        iid = linear_id(rev.remote_id)
        issue = self._issue(iid)
        if self.large and issue is not None:
            self._before_update[iid] = self._issue_tuple(issue)
        native = self._native_issue(rev.key) == iid
        previous = self._writable_meta(issue)
        if self.large and previous is not None and self._card_record(issue, rev.key) is None:
            raise TransportRefused("card_record_unverified")
        ack = self._issue_ack(iid)
        if ack is not None and (issue is None or self._issue_tuple(issue) != ack[:4]):
            raise TransportRefused("acknowledged_issue_changed")
        if native and issue is not None:
            refused = _native_egress(issue.get("title"), issue.get("description"), real_text=self.real_text,
                                     large=self.large)
            if refused:
                raise TransportRefused(refused)
        if native and previous is not None and (previous.get("native") != iid or previous.get("task_id") != rev.key):
            raise TransportRefused("native_record_changed")
        if native and previous is None:
            # Bind by writing only the record. Even if the person edited status/priority after poll, neither field
            # is in a mutation input. The record keeps the observed Linear values alongside the local baseline.
            if issue is None:
                raise TransportRefused("native_issue_unreadable")
            if not self._complete_attachments(issue) or self._foreign_record(issue):
                raise TransportRefused("native_attachments_unproven")
            if not (issue.get("title") == title
                    and self._ours("card", iid, issue.get("description") or "", body)):
                raise TransportRefused("native_text_differs")
            live_status, live_priority = self._native_values(issue)
            if not isinstance(live_status, str) or type(live_priority) is not int or live_priority not in _PRIORITY_IN:
                raise TransportRefused("native_workflow_unreadable")
            self._put_meta(iid, rev.key, {"schema": SCHEMA, "task_id": rev.key, "comments": {}, "links": {},
                                         "native": iid, "native_kept": {"status": live_status, "priority": live_priority},
                                         "card": {"id": st["id"], "title": title, "body": body,
                                                  "status": st["status"], "priority": st["priority"]}})
            return
        self.setup()
        state_id = self._states.get(str(st["status"]).capitalize())
        kept = previous.get("native_kept", {}) if native and previous else {}
        if state_id is None and "status" not in kept:
            raise TransportRefused(f"workflow_state_missing:{st['status']}")
        fields = {"title": title, "description": body, "priority": out_priority(st["priority"]), "stateId": state_id}
        if issue is None:  # create-only: an id that exists is read and compared, never updated over
            if not self._mutate("IssueCreate", {"input": {"id": iid, "teamId": self.team_id, **fields}}):
                issue = self._read_retry(lambda: self._issue(iid))
                if issue is None:
                    raise LinearError("IssueCreate: id exists but is not readable yet")
                previous = self._writable_meta(issue)
                if not (_same(issue.get("title"), title) and self._ours("card", iid, issue.get("description"), body)
                        and issue.get("priority") == fields["priority"]):
                    raise TransportRefused("unconfirmed_create_differs")
        elif ack is not None and previous is None:
            if not self._complete_attachments(issue) or self._foreign_record(issue):
                raise TransportRefused("card_attachments_unproven")
            # A scoped create receipt proves this is our issue even when the matching record never landed.
            update = dict(fields)
            if issue.get("title") == title:
                update.pop("title")
            if self._ours("card", iid, issue.get("description"), body):
                update.pop("description")
            for field, current in zip(("stateId", "priority"), (self._states.get(ack[2]), ack[3])):
                if fields[field] == current:
                    update.pop(field)
            if update:
                self._mutate("IssueUpdate", {"id": iid, "input": update})
        elif previous is None:
            if self.large and (issue.get("title") != title or self._native_values(issue) != (
                    str(st["status"]).capitalize(), fields["priority"])):
                raise TransportRefused("unconfirmed_create_differs")
            if not (_same(issue.get("title"), title) and self._ours("card", iid, issue.get("description"), body)
                    and issue.get("priority") == fields["priority"]):   # B3: priority as text: no record, no baseline
                # our create landed without its record and the text has changed since: never update over it
                raise TransportRefused("unconfirmed_create_differs")
            if (issue.get("priority"), (issue.get("state") or {}).get("name")) != (
                    fields["priority"], str(st["status"]).capitalize()):
                self._mutate("IssueUpdate", {"id": iid, "input": fields})
            # else: the create landed whole (a process lost before its record went): only the record is sent
        else:   # B3: only the guarded fields off the confirmed tuple; a priority Linear holds already is not sent
            unsent = lo.unsent_fields(self.conn, rev.key, st) | (
                {"priority"} if issue.get("priority") == fields["priority"] else set())
            kept = dict(kept)
            for field, wire, live, target in zip(
                    ("status", "priority"), ("stateId", "priority"), self._native_values(issue),
                    (str(st["status"]).capitalize(), fields["priority"])):
                if field not in kept:
                    continue
                if field == "status" and live is not None and live == lo.write_back(self.conn, rev.key):
                    # t_4ddd96ba: a person's move that was answered: the local status goes over it
                    if fields[wire] is None:
                        raise TransportRefused(f"workflow_state_missing:{st['status']}")
                    del kept[field]
                    continue
                if st[field] == previous["card"][field] or (
                        field == "priority" and out_priority(st[field]) == out_priority(previous["card"][field])):
                    if ack is None or wire not in ack[4].split() or live == kept[field]:
                        fields.pop(wire)
                        if field == "priority" and live == target and live != kept[field]:
                            del kept[field]   # the provider moved onto the unchanged local bucket
                        continue
                    keep_wire = self._states.get(kept[field]) if field == "status" else kept[field]
                    if keep_wire is None:
                        raise TransportRefused(f"native_{field}_changed")
                    fields[wire] = keep_wire
                    unsent.discard(field)
                    continue
                if ack is None and live not in (kept[field], target) and not (
                        field == "priority" and str(live) == lo.confirmed_guard(self.conn, rev.key, field)):
                    raise TransportRefused(f"native_{field}_changed")
                if live == target:
                    fields.pop(wire)
                elif fields[wire] is None:
                    raise TransportRefused(f"workflow_state_missing:{st['status']}")
                del kept[field]
            update = {k: v for k, v in fields.items() if {"description": "body"}.get(k, k) not in unsent}
            if self._native_values(issue)[0] == str(st["status"]).capitalize():
                update.pop("stateId", None)
            if self.large:
                if issue.get("title") == title:
                    update.pop("title", None)
                elif ack is not None and "title" in ack[4].split():
                    update["title"] = title
                if self._ours("card", iid, issue.get("description"), body):
                    update.pop("description", None)
                elif ack is not None and "description" in ack[4].split():
                    update["description"] = body
                if fields.get("stateId") == self._states.get(self._native_values(issue)[0]):
                    update.pop("stateId", None)
                if ack is not None and "priority" in ack[4].split() and "priority" in fields and ack[3] != fields["priority"]:
                    update["priority"] = fields["priority"]
            if update:
                self._mutate("IssueUpdate", {"id": iid, "input": update})
        self.owned.add(iid)
        meta = previous or {"schema": SCHEMA, "task_id": rev.key, "comments": {}, "links": {}}
        if "native_kept" in meta:
            meta["native_kept"] = kept
        meta["card"] = {"id": st["id"], "title": title, "body": body, "status": st["status"],
                        "priority": st["priority"]}
        if native:   # the app's claim that this record belongs to the person's issue it sits on (recovery reads it)
            meta["native"] = iid
        self._put_meta(iid, rev.key, meta)

    def _send_comment(self, rev: lo.Revision) -> None:
        st = rev.payload["state"]
        body = _project("comment", st["body"], self.real_text, released=self._released("comment", rev.key))
        card = st["task_id"]
        issue = self._card_issue(card)
        iid, cid = issue["id"], linear_id(rev.remote_id)
        expected = comment_entry(cid, body, self._attribution(rev.key, st))
        meta = self._comment_meta(issue, card)
        index = meta["comments"]
        if rev.key in index and index[rev.key] != expected:
            raise TransportRefused("comment_index_mismatch")  # legacy entries are never upgraded
        node = self._comment(cid)
        if node is not None:
            self._verify_comment(node, cid, iid, body)
        if self._planned_comments is not None:
            # Keep preflight cumulative without treating the simulated create as provider proof.
            baseline, planned = self._planned_comments.get(iid, (self._comment_record_metadata(issue, card), {}))
            planned = {**planned, rev.key: expected}
            self._put_meta(iid, card, {**meta, "comments": {**index, **planned}}, check_only=True)
        elif rev.key not in index:
            self._put_meta(iid, card, {**meta, "comments": {**index, rev.key: expected}}, check_only=True)
        if node is None and not self._mutate("CommentCreate", {"input": {"id": cid, "issueId": iid, "body": body}}):
            raise LinearError("CommentCreate: id appeared after read; retry with a fresh read")
        if self._planned_comments is not None:
            self._planned_comments[iid] = (baseline, planned)
        else:
            self._publish_comment(rev, {iid: self._comment_record_metadata(issue, card)})

    def _verified_comment_card(self, issue: dict, card: str) -> dict:
        """With a same-batch issue ack, require the exact matching card record as well as the live issue.

        Ordinary card confirmation still owns clearing the ack. A comment may not repair a partial card write.
        """
        meta = self._card_record(issue, card)
        if meta is None:
            raise TransportRefused(f"card_record_unverified:{card}")
        ack = self._issue_ack(issue["id"])
        if ack is not None:
            local = cap._state(self.conn, "card", card)
            if local is None or self._issue_tuple(issue) != ack[:4]:
                raise TransportRefused(f"card_record_unverified:{card}")
            title, body = self._wire(card, local["title"], local["body"])
            released = self._released("card", card)
            expected = {"id": card, "title": _project("title", title, self.real_text, released=released),
                        "body": _project("body", body, self.real_text, large=self.large, released=released),
                        "status": local["status"], "priority": local["priority"]}
            if meta["card"] != expected:
                raise TransportRefused(f"card_record_unverified:{card}")
        return meta

    def _publish_comment(self, rev: lo.Revision, expected_meta: dict) -> None:
        st = rev.payload["state"]
        card, cid = st["task_id"], linear_id(rev.remote_id)
        body = _project("comment", st["body"], self.real_text, released=self._released("comment", rev.key))
        node = self._comment(cid)
        if node is None:
            return  # no proof yet; final read/retry will leave it pending, not create a second id
        issue = self._verify_comment(node, cid, self._card_iid(card), body)
        meta = self._comment_meta(issue, card)
        iid = issue["id"]
        index, expected = meta["comments"], comment_entry(cid, body, self._attribution(rev.key, st))
        if rev.key not in index:
            # A simulated index write on this issue already checked the provider base in this phase.
            if iid not in self._sim_issues and self._comment_record_metadata(issue, card) != expected_meta[iid]:
                raise TransportRefused("comment_attachment_changed")
            self._put_meta(iid, card, {**meta, "comments": {**index, rev.key: expected}})
        elif index[rev.key] != expected:
            raise TransportRefused("comment_index_mismatch")

    def _comment(self, cid: str) -> Optional[dict]:
        data, err = self._call("Comment", {"id": cid})
        node = data.get("comment")
        if err and (node is not None or "not found" not in err):
            raise LinearError("Comment: read failed")
        return node

    def _verify_comment(self, node: dict, cid: str, iid: Optional[str], body: str) -> dict:
        issue = self._scoped(node.get("issue"))
        user = node.get("user")
        if node.get("id") != cid or iid is None or issue.get("id") != iid:
            raise TransportRefused("comment_identity_mismatch")
        if not isinstance(user, dict) or user.get("id") != self.me:
            raise TransportRefused("comment_actor_mismatch")
        # For valid UTF-8, string equality is byte equality (no normalization or case folding).
        if node.get("body") != body:
            raise TransportRefused("comment_body_mismatch")
        return issue

    def _send_link(self, rev: lo.Revision) -> None:
        child = rev.key.partition(">")[2]
        if rev.payload.get("deleted") is True:
            rid = self._sent("card", key=child)
            issue = self._issue(linear_id(rid)) if rid else None
            if issue is None:
                raise TransportRefused("link_removal_child_unreadable")
            self._require_card_record(issue, child)
            self._verify_link_source(issue, child)
            previous = self._meta(issue)["links"].get(rev.key)
            if previous is not None:
                kind = self._link_kind(rev.key, previous)
                prior = lo.removed_kind(rev.key, rev.payload)
                # A new local removal may supersede a confirmed older edge or tombstone,
                # e.g. a re-add/change and unlink collapsed into one captured generation.
                if (kind is not None and previous != rev.payload
                        and (previous.get("deleted") is True or (prior is not None and kind != prior))
                        and not lo.matches_confirmed_link(self.conn, rev.key, previous)):
                    raise TransportRefused("link_removal_kind_conflict")
            elif rev.payload.get("removed_kind") is not None:
                raise TransportRefused("link_removal_evidence_missing")
        else:
            issue = self._card_issue(child)  # no native relation; the link lives only on the child's attachment
        meta = self._writable_meta(issue) or {"schema": SCHEMA, "task_id": child, "comments": {}, "links": {}}
        meta.setdefault("links", {})[rev.key] = rev.payload
        self._put_meta(issue["id"], child, meta)

    def _read_retry(self, fetch: Callable[[], Any], ok: Callable[[Any], bool] = lambda v: v is not None) -> Any:
        if self._pre is not None:   # a batch reads what one request answered: asking again changes nothing
            return fetch()
        got = None
        for delay in READ_DELAYS:
            self.sleep(delay)
            got = fetch()
            if ok(got):
                break
        return got

    def read(self, kind: str, remote_id: str) -> Optional[dict]:
        want = self._expect.get((kind, remote_id))
        if want is None:
            return self._read_once(kind, remote_id)
        if self._pre is not None:   # a batch retries its read-back request as a whole (kanban_linear_out)
            got = self._read_once(kind, remote_id)
            if lo._matches(got, *want):
                self._expect.pop((kind, remote_id), None)
            return got
        got = self._read_retry(lambda: self._read_once(kind, remote_id), lambda v: lo._matches(v, *want))
        if lo._matches(got, *want):
            self._expect.pop((kind, remote_id), None)
        return got

    def _read_once(self, kind: str, remote_id: str) -> Optional[dict]:
        key = self._sent(kind, rid=remote_id)
        if key is None:
            return None
        if kind == "comment":
            return self._read_comment(key, linear_id(remote_id))
        try:
            if kind == "card":
                issue = self._issue(linear_id(remote_id))
            else:  # the child card's issue; a read never sends, so an unsent child reads as absent
                child = self._sent("card", key=key.partition(">")[2])
                issue = self._issue(linear_id(child)) if child else None
        except TransportRefused:
            return None  # not ours to read: skipped
        local = cap._state(self.conn, kind, key) or {}
        if self.large and issue is not None:
            target = key if kind == "card" else key.rpartition(">")[2]
            meta = self._card_record(issue, target)
        else:
            meta = self._meta(issue)
        ack = self._issue_ack(issue["id"]) if issue is not None and kind == "card" else None
        if issue is None or (meta is None and ack is None):
            return None
        meta = meta or {}
        if kind == "link":
            self._verify_link_source(issue, key.partition(">")[2])
            record = meta["links"].get(key)
            if record is not None:
                link_kind = self._link_kind(key, record)
                if link_kind is not None:
                    parent, _, child = key.partition(">")
                    mode = "removed" if record.get("deleted") else "active"
                    return _CheckpointReadback(record, [mode, parent, child, link_kind])
            return record

        card = meta.get("card") or {}
        live_state = (issue.get("state") or {}).get("name")  # status and priority as Linear holds them now
        status = card.get("status") if live_state == str(card.get("status")).capitalize() else f"linear:{live_state}"
        lin = issue.get("priority")   # B3: a bucket equal to the local value's holds the exact local value
        priority = local.get("priority") if lin == out_priority(local.get("priority")) else _PRIORITY_IN.get(lin, lin)
        native = meta.get("native") == issue.get("id")
        kept = meta.get("native_kept") if native else None
        facts = {}
        request = self._status_request(issue, meta, local.get("status"))
        if request:
            facts["status_request"] = request
        from hermes_cli import kanban_linear_checkpoint as cp
        checkpoint = self.conn is not None and cp._present(self.conn)
        if self.large or native or checkpoint:
            text_stale = issue.get("title") != card.get("title") or not self._ours(
                "card", issue["id"], issue.get("description") or "", card.get("body"))
            facts["record_priority"] = card.get("priority")
        if self.large:
            # Check the exact recovery record separately from the live values used for collision detection.
            facts.update(record_status=card.get("status"), partial_record=text_stale)
        if native or checkpoint:
            facts["record_stale"] = text_stale
        if isinstance(kept, dict):
            if "status" in kept:
                status = card.get("status")
            if type(kept.get("priority")) is int:
                initial = kept["priority"]
                facts["initial_priority"] = str(initial)
                if lin != initial and lin == out_priority(card.get("priority")):
                    facts["record_stale"] = True   # the old initial-bucket exception must be retired
        live_title = issue.get("title") if self.large else self._live_title(issue, card, native)
        body = self._body(issue, card, local.get("body"))
        if ack is not None:
            actual = self._issue_tuple(issue)
            changes = [f for f, got, expected in zip(("title", "body", "status", "priority"),
                                                     actual or (None,) * 4, ack) if got != expected]
            facts.update(ack_issue=issue["id"], ack_changes=changes, ack_observed=actual)
            if "priority" in ack[4].split():
                facts["ack_priority"] = True
            if "description" in ack[4].split() and card and not self._stored_is(
                    "card", issue["id"], self._exact(card.get("body")), issue.get("description")):
                facts["partial_record"] = True
            if not changes:
                # Use the exact wire baseline (not today’s draft) to recognise an older acknowledged revision.
                # Only decode the current source if the stored-form receipt also proves that exact source.
                status = ack[2].lower() if "status" not in (kept or {}) else status
        if self.large and text_stale and not facts.get("ack_changes"):
            source = eg.strip_origin_stamp(self._wire(key, None, local.get("body"))[1])
            live = issue.get("description") or ""
            if source is not None and self._stored_is("card", issue["id"], self._exact(source), live):
                body = _prefix(local.get("body")) + source
        payload = {"kind": "card", "key": key, **facts, "state": {
            "id": card.get("id"), "status": status, "priority": priority, "assignee": local.get("assignee"),
            "title": self._unwire(key, local, "title", live_title),
            "body": self._unwire(key, local, "body", body)}}
        proof = self._checkpoint_card(issue, key)
        state = ["record", key, card.get("status"), card.get("priority")] if self.as_of else None
        return _CheckpointReadback(payload, proof, state) if proof else payload

    def _checkpoint_card(self, issue, key):
        # A normal confirmation can compare only live text. For a checkpoint
        # also require the exact source-form attachment and its provenance.
        try:
            self._verify_link_source(issue, key)
        except TransportRefused:
            return None
        raw = next(a["metadata"] for a in issue["attachments"]["nodes"] if a["url"] == self._url(key))
        card = raw.get("card")
        if (isinstance(card, dict) and card.get("id") == key and isinstance(card.get(_WIRE_BODY), str)
                and isinstance(card.get("title"), str) and card["title"] == issue.get("title")
                and self._ours("card", issue["id"], issue.get("description") or "", card[_WIRE_BODY])):
            # _ours: the live description is the exact source or the W7 stored form of exactly that source.
            # Bind both, so a later person edit or a rewritten attachment source cannot match.
            return ["card", key, issue["id"], card["title"], card[_WIRE_BODY],
                    self._exact(issue.get("description") or "")]

    def _read_comment(self, key: str, cid: str) -> Optional[dict]:
        node = self._comment(cid)
        if node is None:
            return None
        local = cap._state(self.conn, "comment", key)
        if local is None:
            return None
        try:
            card = local["task_id"]
            released = self._released("comment", key)
            body = _project("comment", local.get("body"), self.real_text, released=released)
            issue = self._verify_comment(node, cid, self._card_iid(card), body)
            index = self._comment_binding(issue, card).get("comments", {})
            if isinstance(index, dict) and key not in index:
                return {"comment_index_missing": True}  # not confirmation; try repairing the index
            if not isinstance(index, dict):
                raise TransportRefused("comment_index_mismatch")
            entry = index[key]
            # t_d94d416c: an attributed entry must carry this comment's exact stored author label and created_at
            # (whatever the board's current opt-in says: what was confirmed is what the receipt binds).
            attributed = isinstance(entry, dict) and (ATTRIBUTION_AUTHOR in entry or ATTRIBUTION_TIME in entry)
            attr = attribution(local.get("author"), local.get("created_at"), released) if attributed else None
            exact = entry_is(entry, cid, body, attr)   # strict: an equal float or bool never certifies
            if not exact and not (
                    entry == {"id": cid, "h": comment_hash(body)} and lo.retained_comment_id(self.conn, key)):
                raise TransportRefused("comment_index_mismatch")
        except TransportRefused as exc:
            return {"comment_refusal": exc.code}
        payload = lo._payload("comment", key, local)
        if not exact:
            return payload  # retained legacy index: operational acknowledgement only
        return _CheckpointReadback(payload, comment_record(card, int(key), cid, body, attr))

    def _attribution(self, key: str, st: dict) -> Optional[tuple]:
        """The comment's ``(author, created_at)`` for its index entry on an opted-in board, else None."""
        return attribution(st.get("author"), st.get("created_at"),
                           self._released("comment", key)) if self.attribution else None

    def attribution_cards(self) -> list:
        """t_d94d416c: ``[(card, [comment keys])]``, every mapped comment of every included card, grouped so the
        upgrade writes each card's record once (sorted; an excluded card's comments are neither read nor attributed)."""
        cards: dict = {}
        for (key,) in self.conn.execute("SELECT key FROM kanban_linear_out_sent WHERE kind='comment'"):
            local = cap._state(self.conn, "comment", key)
            if local is not None and lo.included(self.conn, local["task_id"]):
                cards.setdefault(local["task_id"], []).append(key)
        return sorted((card, sorted(keys, key=int)) for card, keys in cards.items())

    def _issue_comments(self, iid: str) -> dict:
        """Every comment of the issue ``iid``, paged (100 a request) through the scoped ``Comments`` read: id -> node."""
        def fetch(after):
            data, err, _ = self._request("Comments", DOCS["Comments"], {"id": iid, "after": after})
            node = data.get("issue")
            if err or not isinstance(node, dict) or node.get("id") != iid:
                raise LinearError("attribution: comment listing read failed")
            return self._scoped(node).get("comments")

        return {n.get("id"): n for n in self._recovery_page(fetch)}

    def _attribution_secret(self, key: str, local: dict) -> str:
        """E1 for the upgrade: the remembered or fresh secret_pattern refusal of the comment's body or author label
        ('' when none). A fresh one is written down, so a process whose redactor does not know the value still
        refuses it. Only the code is returned, never the label."""
        rev = lo.Revision("comment", key, 0, "", lo._payload("comment", key, local))
        texts = {"comment": local.get("body"), "author": local.get("author")}
        held = lo._secret_remembered(self.conn, rev, texts)
        if held:
            return held.rpartition(": ")[2]
        try:
            released = self._released("comment", key)
            _project("comment", local.get("body"), self.real_text, released=released)
            attribution(local.get("author"), local.get("created_at"), released)
        except TransportRefused as exc:
            lo._secret_remember(self.conn, rev, texts, f"comment {key}: {exc.code}")
            return exc.code
        return ""

    def upgrade_attribution(self, card: str, keys: list, before_write: Callable[[list], None]) -> tuple:
        """t_d94d416c: explicit, idempotent upgrade of ONE card's confirmed comments: each index entry gets its
        stored author label and created_at. ``(done, refused)``: ``done`` key -> (``upgraded`` | ``already``, checkpoint
        record), ``refused`` key -> code. One record write for the whole card.

        A comment qualifies only on independent evidence: its key confirmed locally with the mapped remote id the entry
        names, the comment listed under the card's own issue in the pinned team, app-authored, its fresh bytes exactly
        the local projected body. Its entry must then be the plain exact-v1 entry of those bytes or the known legacy
        ``{id, h}`` shape (``h`` never consulted); anything else is refused untouched. Never creates a comment, never
        writes the issue's title or description. ``before_write(keys)`` runs (and must commit) before the provider
        write; the write is confirmed only by a fresh scoped read-back of the record and of every comment's bytes.
        LinearError from the write or read-back: the outcome is unknown (re-run)."""
        if not self.attribution:   # the board's comment_attribution approval for this destination, whatever the caller
            raise TransportRefused("attribution_not_approved")
        if not lo.recoverable_task_id(card):
            raise TransportRefused(lo.CARD_ID)
        if not lo.included(self.conn, card):
            raise TransportRefused(f"card_excluded:{card}")
        card_rid = self._sent("card", key=card)
        if card_rid is None:
            raise TransportRefused("card_unmapped")
        iid = linear_id(card_rid)
        done, refused, want = {}, {}, {}
        for key in keys:
            local = cap._state(self.conn, "comment", key)
            rid = self._sent("comment", key=key)
            if local is None or local["task_id"] != card or rid is None or not self.conn.execute(
                    "SELECT 1 FROM kanban_linear_out_confirmed WHERE kind='comment' AND key=?", (key,)).fetchone():
                refused[key] = "comment_unconfirmed"
                continue
            code = self._attribution_secret(key, local)
            if code:
                refused[key] = code
                continue
            released = self._released("comment", key)
            want[key] = (linear_id(rid), _project("comment", local["body"], self.real_text, released=released),
                         attribution(local["author"], local["created_at"], released))
        if not want:
            return done, refused
        issue = self._read_retry(lambda: self._issue(iid))
        if issue is None:
            raise TransportRefused("issue_unreadable")
        live = self._issue_comments(iid)
        before = self._comment_record_metadata(issue, card)
        meta = self._comment_meta(issue, card)
        index = meta["comments"]
        if not isinstance(before, dict) or before.get("comments") != index:
            raise TransportRefused("comment_attachment_unproven")
        if meta != self._meta(issue):
            raise TransportRefused("comment_attachment_changed")   # a pending link repair is an ordinary sync's
        writes = {}
        for key, (cid, body, attr) in want.items():
            node, entry = live.get(cid), index.get(key)
            if node is None:
                refused[key] = "comment_unreadable"
            elif not isinstance(node.get("user"), dict) or node["user"].get("id") != self.me:
                refused[key] = "comment_actor_mismatch"
            elif node.get("body") != body:   # exact bytes: string equality on valid UTF-8, no normalization
                refused[key] = "comment_body_mismatch"
            elif entry_is(entry, cid, body, attr):
                done[key] = ("already", comment_record(card, int(key), cid, body, attr))
            elif entry is None:
                refused[key] = "comment_index_missing"   # never created here: an ordinary sync owns that
            elif entry_is(entry, cid, body, None) or legacy_entry(entry, cid):
                writes[key] = comment_entry(cid, body, attr)
            else:
                refused[key] = "comment_index_mismatch"   # unknown shape, another id or other attribution
        if writes:
            # Rewrite the record exactly as read (wire form, card body under src), changing only these entries.
            expected = {**before, "comments": {**index, **writes}}
            self._put_meta(iid, card, expected, check_only=True)   # size refusal BEFORE any receipt is dropped
            before_write(sorted(writes, key=int))
            self._put_meta(iid, card, expected)
            fresh = self._read_retry(lambda: self._issue(iid))
            after = self._comment_record_metadata(fresh, card) if fresh is not None else None
            again = self._issue_comments(iid)
            if (after != expected or not self._comment_attachment(fresh, card)
                    or any(not entry_is(after["comments"].get(k), want[k][0], want[k][1], want[k][2])
                           for k in writes)
                    or any(again.get(want[k][0], {}).get("body") != want[k][1]
                           or (again[want[k][0]].get("user") or {}).get("id") != self.me
                           for k in [*writes, *done])):
                raise LinearError("attribution: scoped read-back does not show exactly the upgraded entries")
            for key in writes:
                cid, body, attr = want[key]
                done[key] = ("upgraded", comment_record(card, int(key), cid, body, attr))
        return done, refused

    def _comment_binding(self, issue: dict, card: str) -> dict:
        if not self._comment_attachment(issue, card):
            raise TransportRefused("comment_attachment_unproven")
        return self._verified_comment_card(issue, card) if self.large else self._meta(issue) or {}

    def _comment_meta(self, issue: dict, card: str) -> dict:
        self._comment_binding(issue, card)
        meta = self._writable_meta(issue) or {"schema": SCHEMA, "task_id": card, "comments": {}, "links": {}}
        if not isinstance(meta.get("comments"), dict):
            raise TransportRefused("comment_index_mismatch")
        return meta

    def _comment_record_metadata(self, issue: dict, card: str) -> Optional[dict]:
        # Compare the unmodified wire record, not _writable_meta's link repairs or _meta's body decoding.
        return next((node["metadata"] for node in issue["attachments"]["nodes"]
                     if node["url"] == self._url(card)), None)

    def _comment_attachment(self, issue: dict, card: str) -> bool:
        """Only an absent record or this card's uniquely visible app-authored record can receive an index."""
        if not self._complete_attachments(issue):
            return False
        prefix = f"{URL_ROOT}{self.namespace}/"
        nodes = [n for n in issue["attachments"]["nodes"] if n["url"].startswith(prefix)]
        if not nodes:
            return True
        meta = self._meta(issue)
        return (len(nodes) == 1 and nodes[0]["url"] == self._url(card)
                and isinstance(nodes[0].get("creator"), dict) and nodes[0]["creator"].get("id") == self.me
                and meta is not None and meta.get("task_id") == card)

    @staticmethod
    def _live_title(issue: dict, card: dict, native: bool) -> Optional[str]:
        live, stored = issue.get("title"), card.get("title")
        return stored if not native and _same(live, stored) else live

    def _body(self, issue: dict, card: dict, local_body: Optional[str]) -> str:
        """Linear's description (the stored source when it still reads equal, or reads as the form Linear returned
        for our write of it: W7), with the local ``origin:`` header (never sent) put back."""
        ours = self._ours("card", issue.get("id"), issue.get("description"), card.get("body"))
        text = card["body"] if ours else (issue.get("description") or "")
        return _prefix(local_body) + text

    # --- read-only recovery inventory (no edit cursors, echo suppression or operational SQL) ----------------
    @staticmethod
    def _recovery_page(fetch):
        cursor, seen = None, set()
        for _ in range(_RECOVERY_MAX_PAGES):
            page = fetch(cursor)
            nodes = page.get("nodes") if isinstance(page, dict) else None
            info = page.get("pageInfo") if isinstance(page, dict) else None
            if (not isinstance(nodes, list) or any(not isinstance(n, dict) for n in nodes)
                    or not isinstance(info, dict) or type(info.get("hasNextPage")) is not bool):
                raise LinearError("recovery: invalid inventory page")
            yield from nodes
            if not info["hasNextPage"]:
                return
            cursor = info.get("endCursor")
            if not nodes or not isinstance(cursor, str) or not cursor or cursor in seen:
                raise LinearError("recovery: incomplete or repeated inventory cursor")
            seen.add(cursor)
        raise LinearError("recovery: inventory page limit exceeded")

    def recovery_issues(self):
        def fetch(after):
            data, err, _ = self._request("RecoveryIssues", _RECOVERY_ISSUES,
                                         {"team": self.team_id, "first": PAGE, "after": after})
            if err:
                raise LinearError("recovery: issue inventory read failed")
            return data.get("issues")

        for node in self._recovery_page(fetch):
            yield self._scoped(node)

    def recovery_children(self, issue, field):
        def fetch(after):
            if after is None:
                return issue.get(field)
            op, doc = (("RecoveryAttachments", _RECOVERY_ATTACHMENTS) if field == "attachments"
                       else ("Comments", DOCS["Comments"]))
            data, err, _ = self._request(op, doc, {"id": issue["id"], "after": after})
            node = data.get("issue")
            if err or not isinstance(node, dict) or node.get("id") != issue["id"]:
                raise LinearError(f"recovery: {field} inventory read failed")
            return self._scoped(node).get(field)

        nodes = self._recovery_page(fetch)
        return self._join(list(nodes)) if self.split_index and field == "attachments" else nodes

    # --- native state and incoming blocks, read fresh right before a claim (t_e97fdbfa) ------------------------
    def observe_native(self, issue_id: str) -> NativeObservation:
        """One fresh, uncached read of the issue ``issue_id`` (its immutable UUID, not an identifier like ``KAN-12``):
        its workflow state and every native ``blocks`` relation INTO it, as a :class:`NativeObservation`.

        Exactly one ``IssueNativeObservation`` request per call. It goes straight to :meth:`_request`, so no batch
        copy, prefetch or memo answers it, and no ``updatedAt``, history or cache field is read. It writes nothing,
        does not add the issue to ``owned`` and decides nothing. The caller owns any approval or claim policy.

        Raises :class:`TransportRefused` for an id that is not a UUID (``native_observation:issue_id_invalid``, before
        any request) and for an issue outside the pinned team or with no team (``team_pin:issue_outside_team``).
        Raises :class:`LinearError` when there is no usable reply (as every read here does). Every other doubt is
        an incomplete observation (``complete=False``, ``blocked_by=None``), never an empty blocker set: a missing
        or archived issue, any GraphQL error (even next to data), a reply for another issue, missing state, a
        malformed relations connection, more than one page (``hasNextPage`` true), a repeated relation id, an
        unknown relation type, an edge that does not point INTO this issue, a missing blocker, or a blocker
        outside the team. ``related``/``duplicate``/``similar`` relations are checked for direction and then left
        out; only ``blocks`` is reported, and it stays a block."""
        return self._observe(issue_id, workflow_only=False)

    def _observe(self, issue_id: str, *, workflow_only: bool) -> NativeObservation:
        try:
            valid = isinstance(issue_id, str) and str(uuid.UUID(issue_id)) == issue_id.lower()
        except ValueError:
            valid = False
        if not valid:
            raise TransportRefused("native_observation:issue_id_invalid")
        issue_id = issue_id.lower()
        data, err, _ = self._request(NATIVE_OBSERVATION_OP, _NATIVE_OBSERVATION, {"id": issue_id})

        def incomplete(reason: str) -> NativeObservation:
            return NativeObservation(issue_id, False, reason)

        node = data.get("issue")
        if node is None:
            return incomplete("issue_missing" if not err or "not found" in err else "read_errors")
        if err:
            return incomplete("read_errors")
        if not isinstance(node, dict):
            return incomplete("issue_missing")
        self._scoped(node)
        if node.get("id") != issue_id:
            return incomplete("issue_id_mismatch")
        if "archivedAt" not in node:
            return incomplete("archive_unknown")
        if node["archivedAt"] is not None:
            return incomplete(ISSUE_ARCHIVED)
        state = node.get("state")
        if not (isinstance(state, dict) and isinstance(state.get("id"), str) and state["id"]
                and isinstance(state.get("name"), str) and state["name"]):
            return incomplete("state_missing")
        if workflow_only:
            return NativeObservation(issue_id, False, "workflow_only", state_name=state["name"])
        conn = node.get("inverseRelations")
        nodes = conn.get("nodes") if isinstance(conn, dict) else None
        info = conn.get("pageInfo") if isinstance(conn, dict) else None
        if (not isinstance(nodes, list) or not isinstance(info, dict) or type(info.get("hasNextPage")) is not bool
                or len(nodes) > NATIVE_RELATIONS_FIRST):
            return incomplete("relations_malformed")
        if info["hasNextPage"]:
            return incomplete("relations_truncated")
        blocks, seen, parents = [], set(), set()
        for rel in nodes:
            if not (isinstance(rel, dict) and isinstance(rel.get("id"), str) and rel["id"]
                    and isinstance(rel.get("type"), str) and rel["type"]):
                return incomplete("relations_malformed")
            if rel["id"] in seen:
                return incomplete("relation_ambiguous")
            seen.add(rel["id"])
            src, dst = rel.get("issue"), rel.get("relatedIssue")
            src_id = src.get("id") if isinstance(src, dict) else None
            if not isinstance(dst, dict) or dst.get("id") != issue_id or src_id == issue_id:
                return incomplete("relation_wrong_direction")
            if not isinstance(src_id, str) or not src_id:
                return incomplete("blocker_missing")
            try:
                if str(uuid.UUID(src_id)) != src_id or src_id == issue_id.lower():
                    return incomplete("relation_ambiguous")
            except ValueError:
                return incomplete("blocker_missing")
            for endpoint in ((dst,) if rel["type"] in NATIVE_NON_BLOCK_TYPES else (src, dst)):
                team = endpoint.get("team")
                if not isinstance(team, dict) or team.get("id") != self.team_id:
                    return incomplete("blocker_outside_team")
            if rel["type"] in NATIVE_NON_BLOCK_TYPES:
                continue
            if rel["type"] != NATIVE_BLOCKS:
                return incomplete("relation_type_unknown")
            if src_id in parents:
                return incomplete("relation_ambiguous")
            parents.add(src_id)
            workflow = src.get("state")
            completed = isinstance(workflow, dict) and workflow.get("type") == "completed"
            blocks.append(NativeBlock(rel["id"], src_id, self.team_id, issue_id, completed))
        return NativeObservation(issue_id, True, "", node["team"]["id"], state["id"], state["name"], tuple(blocks))

    # --- kanban_linear_in.Transport --------------------------------------------------------------------------
    def list_issues(self, cursor: Optional[str]) -> li.Page:
        """One page of the team's issues updated at or after the cursor's ``since``; the next cursor moves
        ``since`` to the newest ``updatedAt`` seen only once the last page is read (watermarks make replays no-ops)."""
        c = json.loads(cursor) if cursor else {"since": EPOCH, "after": None, "max": EPOCH}
        variables = {"team": self.team_id, "since": c["since"], "first": PAGE, "after": c["after"]}
        if self._states or (self.post, self.token, f"team:{self.team_id}") in _MEMO:
            self.setup()
            data, err = self._first_page(DOCS["Issues"], variables)
        else:   # B2: the team's states come in the same request; an idle tick is Viewer + this
            data, err = self._first_page(ISSUES_WITH_TEAM, {**variables, "teamId": self.team_id})
            if not err:
                self.setup(data)
        conn_ = data.get("issues")
        if err or not isinstance(conn_, dict) or not isinstance(conn_.get("nodes"), list):
            raise LinearError("Issues: read failed")
        top, out = c["max"], []
        for n in conn_["nodes"]:
            revision = n.get("updatedAt")
            if isinstance(revision, str) and (not self.intake or intake.valid_revision(revision)):
                top = max(top, revision)
            try:
                it = self._remote(self._scoped(n))
            except TransportRefused:
                continue  # outside the pinned team (now or on a continuation page): skipped
            if it is not None:
                out.append(it)
        page = conn_.get("pageInfo") or {}
        more = bool(page.get("hasNextPage")) and bool(page.get("endCursor"))
        nxt = ({"since": c["since"], "after": page["endCursor"], "max": top} if more
               else {"since": top, "after": None, "max": top})
        return li.Page(tuple(out), json.dumps(nxt, sort_keys=True), more)

    def _remote(self, n: dict) -> Optional[li.RemoteIssue]:
        state = n.get("state") if isinstance(n.get("state"), dict) else {}
        user = n.get("creator") if isinstance(n.get("creator"), dict) else {}
        creator = user.get("id")
        creator = creator if isinstance(creator, str) and creator else None
        # t_b4f6da79: exactly a JSON boolean, never truthiness; None when not read (no moratorium_intake) or malformed
        app = user.get("app") if self.verify_creator and isinstance(user.get("app"), bool) else None
        active = user.get("active") if self.verify_creator and isinstance(user.get("active"), bool) else None
        meta = self._meta(n)
        if meta is None:
            hold = None
            # An issue without our record: one a person created in Linear, or our own create whose record has not
            # landed (its creator is this app: never taken in). A person's is handed to native intake only on a board
            # whose owner set intake_creators (t_4cc00b6b); otherwise counted and skipped.
            if not self.intake or creator == self.me:
                self.native_skipped.add(n["id"])
                return None
            if not self._complete_attachments(n):
                hold = "attachments_unproven"
            elif self._foreign_record(n):
                self.native_skipped.add(n["id"])
                return None
            revision = n.get("updatedAt")
            if not intake.valid_revision(revision):
                hold = hold or "revision_unproven"   # never EPOCH: it would name no real revision
                revision = ""
            hold = hold or _native_egress(n.get("title"), n.get("description"), real_text=self.real_text,
                                          large=self.large)
            comments = () if hold else tuple(
                li.RemoteComment(c["id"], (c.get("user") or {}).get("id"), c.get("body") or "")
                for c in self._all_comments(n) if (c.get("user") or {}).get("id") not in (None, self.me))
            desc = n.get("description")
            return li.RemoteIssue(issue_id=n["id"], workspace_id=self.workspace or "", team_id=self.team_id,
                                  updated_at=revision, actor=str(creator or "unknown"),
                                  title=n.get("title"), description="" if desc is None else desc,
                                  comments=comments, native=True, creator=creator, hold=hold,
                                  creator_app=app, creator_active=active,
                                  verified_human=intake._provider_human(creator, n.get("id"), app, active),
                                  state_type=state.get("type") if isinstance(state.get("type"), str) else None)
        task = str(meta["task_id"])
        if "native" in meta and meta["native"] != n["id"]:
            return None   # copied native record, even on a board with no local mapping yet
        native = meta.get("native") == n["id"]
        hold = (_native_egress(n.get("title"), n.get("description"), real_text=self.real_text, large=self.large)
                if native else None)
        rid = self._sent("card", key=task)
        if self.verify_creator and (rid is None or (native and self._native_issue(task) != n["id"])):
            return None  # a record attachment alone cannot establish a local binding
        if rid is not None and linear_id(rid) != n["id"]:
            return None  # a metadata record copied onto another issue: not this card
        history = (n.get("history") or {}).get("nodes") or []
        last = max(history, key=lambda h: h.get("createdAt") or "", default=None)
        actor = ((last or {}).get("actor") or {}).get("id") if last else (n.get("creator") or {}).get("id")
        comments = tuple(li.RemoteComment(c["id"], (c.get("user") or {}).get("id"), c.get("body") or "")
                         for c in self._all_comments(n) if (c.get("user") or {}).get("id") not in (None, self.me))
        by_other = actor is not None and actor != self.me
        card = (meta or {}).get("card") or {}
        local = cap._state(self.conn, "card", task) if task else None
        lin = n.get("priority")
        # B3: a bucket off the confirmed one is a person's even when this app wrote the issue last (a send that left
        # Linear's priority alone), unless it is the local value's bucket (the exact local value stands)
        kept = meta.get("native_kept") if native else None
        initial_priority = kept.get("priority") if isinstance(kept, dict) else None
        confirmed = (str(initial_priority) if type(initial_priority) is int else
                     lo.confirmed_guard(self.conn, task, "priority"))
        moved = (bool(card) and type(lin) is int and lin in _PRIORITY_IN and str(lin) != confirmed
                 and (type(initial_priority) is int or lin != out_priority((local or {}).get("priority"))))
        kept = moved and not by_other
        request = self._status_request(n, meta, local.get("status")) if rid and local else None
        if not native and not by_other and not comments and not kept and not request:
            return None  # a native record also rechecks its staged admission and local identity
        title = description = priority = None
        if kept:
            priority = _PRIORITY_IN.get(lin)
            actor = next((h["actor"]["id"] for h in sorted(history, key=lambda h: h.get("createdAt") or "",
                                                            reverse=True)
                          if (h.get("actor") or {}).get("id") not in (None, self.me)), None)
        if by_other or (native and (n.get("title") != card.get("title") or not self._ours(
                "card", n["id"], n.get("description") or "", card.get("body")))):
            title = self._unwire(task, local or {}, "title", self._live_title(n, card, native))
            desc = (self._body(n, card, (local or {}).get("body")) if card else (n.get("description") or ""))
            description = self._unwire(task, local or {}, "body", desc)
            if moved:
                priority = _PRIORITY_IN.get(lin)
        revision = n.get("updatedAt")
        return li.RemoteIssue(issue_id=n["id"], workspace_id=self.workspace or "", team_id=self.team_id,
                              updated_at=(revision or "") if native else (revision or EPOCH),
                              actor=str(actor or "unknown"), task_id=task, title=title, description=description,
                              priority=priority, comments=comments, native_record=native, creator=creator, hold=hold,
                              verified_human=intake._provider_human(creator, n.get("id"), app, active) if native else None,
                              status_request=request, observed_status=(state.get("name") or "unknown") if rid else None,
                              state_type=state.get("type") if isinstance(state.get("type"), str) else None)

    def _all_comments(self, n: dict) -> list:
        """The issue's comments paged to the end: an issue counts as read only with every comment read."""
        conn_ = n.get("comments") or {}
        nodes = list(conn_.get("nodes") or [])
        while (conn_.get("pageInfo") or {}).get("hasNextPage"):
            data, err = self._call("Comments", {"id": n["id"], "after": conn_["pageInfo"].get("endCursor")})
            if err or not isinstance(data.get("issue"), dict):
                raise LinearError("Comments: read failed")  # an error is never read as a team move
            conn_ = self._scoped(data["issue"]).get("comments")  # the issue may have moved team meanwhile
            if not isinstance(conn_, dict) or not isinstance(conn_.get("nodes"), list):
                raise LinearError("Comments: read failed")
            nodes += conn_["nodes"]
        return nodes


class LocalWire(LinearTransport):
    """Only :meth:`_wire`, which reads the board's own tables: no token and no request (``linear-secrets``)."""

    def __init__(self, conn: sqlite3.Connection, workspace: str, team_id: str) -> None:
        self.conn, self.workspace, self.team_id = conn, workspace, team_id


class DryRunTransport(LinearTransport):
    """P3, ``linear-sync --dry-run``: the real transport, run by the real flush, with every mutation recorded in
    place of being sent. Reads go to Linear. It is always putting a batch together (B1): every mutation, known or not,
    decided by its operation TEXT (:func:`is_mutation`), is recorded and applied to the local copy only, and a read of
    an issue or comment this run would have written answers from that copy, so read-backs confirm exactly as after a
    real send, and every decision (egress refusals, the implicit issue of a comment or link, conflicts, holds) is the
    real run's by construction. ``recorded``: the mutations a real run would make, in order; ``counts``: cards,
    comments and links it would deliver."""

    paced = False   # it counts what all the runs together would send

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self.recorded: list = []
        self.counts = {"card": 0, "comment": 0, "link": 0}
        super().__init__(*args, **kwargs)
        self._collect = []   # never sent: the copy is the whole effect of a dry run

    def prefetch(self, revs: list, attempt: int = 0) -> None:
        """One provider read per batch. The read-back asks Linear nothing: no write left, so the batch's own pre-read
        still stands, and what the batch would have written answers from the copy first (t_28ad7ee6)."""
        if self._pre is None:
            super().prefetch(revs, attempt)

    def _send_card(self, rev: lo.Revision) -> None:
        super()._send_card(rev)
        self.counts["card"] += 1

    def _send_comment(self, rev: lo.Revision) -> None:
        super()._send_comment(rev)
        self.counts["comment"] += 1

    def _send_link(self, rev: lo.Revision) -> None:
        super()._send_link(rev)
        self.counts["link"] += 1

    def _call(self, op: str, variables: dict) -> tuple[dict, str]:
        if is_mutation(DOCS[op]) and (not self.large or op == "IssueUnarchive"):   # a large board's batches: send_batch
            self.recorded.append(op)
        return super()._call(op, variables)

    def _request(self, op: str, doc: str, variables: dict) -> tuple[dict, str, frozenset]:
        if is_mutation(doc):   # the last door: whatever the caller, a mutation never leaves a dry run
            self.recorded.append(op)
            raise LinearError(f"{op}: dry run, not sent")
        return super()._request(op, doc, variables)

    def send_batch(self, revs: list) -> tuple[dict, bool]:
        start = len(self._collect)
        failed, _ = self._collect_revisions(revs)
        if self.large:
            queued = self._collect[start:]
            queued, _, order = self._split_records(queued, [0] * len(queued), _mutation_order(queued, large=self.large))
            if order:
                self.recorded.extend(op for op, *_ in self._write_requests(queued, order))
            for layout in self._layouts.values():
                layout.nothing_sent()
        return failed, False
