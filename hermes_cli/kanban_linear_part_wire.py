"""The transport's half of the comment parts (t_aa79af1e; the board's half is ``kanban_linear_parts``).

A part is an issue of its own below the card's: state Done, priority 0, a title and a description that name the card id and
nothing else of the card. Its one attachment is its record::

    <root>/<namespace>/<card>/part-<n>  {"schema": PART_SCHEMA, "task_id": <card>, "part": <n>, "comments": "ci2:..."}

and the card's own record names the issue of every part (``parts: {"<n>": <issue id>}``), so a part that is gone is missed
by name. A run writes the issue, its record, the comments, the card's record and then the index of the part, every one
under an id that is known before: a run that dies in between is finished by the next one.

A part somebody deleted in Linear is refused by name (``comment_part_missing``) and not made again behind their back. To
have it made again with all its comments: ``linear-unenrol --name <card>``, then ``linear-sync``.
"""
from __future__ import annotations

import json
import re
import uuid
from typing import Any, Optional

from hermes_cli import kanban_db_capture as cap, kanban_linear_comment_index as ci, kanban_linear_out as lo
from hermes_cli import kanban_linear_parts as pt, kanban_linear_split_index as si, linear_client as lc

PART_SCHEMA = "hermes-kanban-linear/1-part"
AUTO_CLOSE = ("the Linear team closes a parent issue with its last sub-issue (autoCloseParentIssues); turn that off for "
              "the team, or its open cards would be closed")
UNREADABLE = "the Linear team's autoCloseParentIssues could not be read"
REFUSED, MISSING, TRASHED = "comment_part_refused", "comment_part_missing", "comment_part_trashed"
_TEAM = "query TeamSettings($id: String!) { team(id: $id) { id autoCloseParentIssues } }"
_POINTER = ("query PartPointer($here: String!, $next: String!) { here: issue(id: $here) { id team { id } }"
            " next: issue(id: $next) { id url team { id } } }")
_URL = re.compile(r"(t_[0-9a-f]+)/part-([2-9]|[1-9][0-9]{1,3})")


def named_by(url: str, prefix: str) -> Optional[tuple[str, int]]:
    """``(card, part)`` when ``url`` is the record of a part in the namespace ``prefix``."""
    match = _URL.fullmatch(url[len(prefix):]) if url.startswith(prefix) else None
    return (match[1], int(match[2])) if match else None


def is_record(meta: Any) -> bool:
    return isinstance(meta, dict) and meta.get("schema") == PART_SCHEMA


def encoded(meta: dict) -> dict:
    """A part's record as it goes on the wire."""
    return {**meta, "comments": ci.encode(meta["comments"], max_labels=ci.MAX_ENTRIES)}


class PartWire:
    """Mixed into ``LinearTransport``. A comment's ``home`` is the name of the record that indexes it: the card's id, or
    ``<card>/part-<n>``."""

    comment_parts = False
    _team_says: Optional[str] = None   # see _team_refusal; None = not asked yet

    def _team_refusal(self: Any) -> str:
        """Why the team's settings allow no part, '' when they do; asked once per run. The setting is ``Boolean`` in
        Linear's schema: null, with no error, is a team in which nobody ever set it, and off (t_bc772a9a)."""
        from hermes_cli.kanban_linear_transport import LinearError, TransportRefused
        if self._team_says is None:
            try:
                data, err, _ = self._request("TeamSettings", _TEAM, {"id": self.team_id})
            except (LinearError, TransportRefused, lc.TokenRefused, lc.TokenPaced, OSError) as exc:
                data, err = {}, str(exc) or type(exc).__name__
            team = data.get("team")
            closes = team.get("autoCloseParentIssues", "") if isinstance(team, dict) else ""
            if not err and closes not in (True, False, None):
                err = "the reply does not have it" if isinstance(team, dict) else "the reply has no team"
            self._team_says = f"{UNREADABLE}: {' '.join(err.split())[:200]}" if err else AUTO_CLOSE if closes else ""
        return self._team_says

    def part_refusal(self: Any) -> str:
        """Why this board may not get a new part, '' when it may."""
        if not self.comment_parts:
            return pt.OFF
        return self._team_refusal()

    def parts_warning(self: Any) -> str:
        """The line ``linear-sync`` prints when a board that has parts is in a team that closes their cards."""
        cards = pt.cards_with_parts(self.conn)
        if not cards or self._team_refusal() != AUTO_CLOSE:
            return ""
        return f"warning: {cards} card(s) have comment parts, and {AUTO_CLOSE}\n"

    def _comment_home(self: Any, card: str, key: str) -> tuple[str, Optional[str]]:
        """``(home, issue id)`` of comment ``key``."""
        from hermes_cli.kanban_linear_transport import linear_id
        part = pt.part_of(self.conn, key)
        return pt.home(card, part), self._card_iid(card) if part == 1 else linear_id(pt.remote_id(self.conn, card, part))

    def _decode_parts(self: Any, nodes: list) -> None:
        """The index of every part's record among an issue's attachments, decoded in place."""
        from hermes_cli import kanban_linear_transport as lt
        for node in nodes:
            url, meta = (node.get("url"), node.get("metadata")) if isinstance(node, dict) else (None, None)
            if not isinstance(url, str) or named_by(url, f"{lt.URL_ROOT}{self.namespace}/") is None:
                continue
            meta = meta if isinstance(meta, dict) else {}
            text = meta.get("comments")
            if isinstance(text, si.Index):
                continue
            try:
                if not is_record(meta) or not isinstance(text, str):
                    raise ci.IndexRefused("part_shape")
                if text not in self._part_cache:
                    self._part_cache[text] = si.Index(ci.decode(text, max_labels=ci.MAX_ENTRIES))
            except ci.IndexRefused as exc:
                raise lt.TransportRefused(f"comment_index_refused: {exc}") from None
            meta["comments"] = self._part_cache[text]

    def _part_record(self: Any, issue: dict, home: str) -> Optional[dict]:
        """The record of the part ``home`` on its issue, None when it has none yet. Anything else there is refused."""
        from hermes_cli.kanban_linear_transport import URL_ROOT, TransportRefused
        card, _, number = home.partition("/part-")
        if not self._complete_attachments(issue) or (issue.get("creator") or {}).get("id") != self.me:
            raise TransportRefused("comment_attachment_unproven")
        nodes = [n for n in issue["attachments"]["nodes"] if n["url"].startswith(f"{URL_ROOT}{self.namespace}/")]
        if not nodes:
            return None
        meta = nodes[0]["metadata"]
        if (len(nodes) != 1 or nodes[0]["url"] != self._url(home) or (nodes[0].get("creator") or {}).get("id") != self.me
                or not is_record(meta) or (meta.get("task_id"), meta.get("part")) != (card, int(number))
                or not isinstance(meta.get("comments"), dict)):
            raise TransportRefused("comment_attachment_unproven")
        return meta

    def _home_meta(self: Any, issue: dict, home: str) -> dict:
        """The record that indexes the comments of ``home``, to write or to compare."""
        from hermes_cli.kanban_linear_transport import TransportRefused
        if "/" not in home:
            return self._comment_meta(issue, home)
        meta = self._part_record(issue, home)
        if meta is None:
            raise TransportRefused("comment_attachment_unproven")
        return meta

    def _home_index(self: Any, issue: dict, home: str) -> Any:
        """The index of the comments of ``home`` as its issue has it, {} when that has none yet."""
        return (self._comment_binding(issue, home) if "/" not in home else self._part_record(issue, home) or {}).get("comments", {})

    def _home_proven(self: Any, issue: dict, home: str) -> bool:
        return self._comment_attachment(issue, home) if "/" not in home else self._part_record(issue, home) is not None

    def _put_home(self: Any, iid: Optional[str], home: str, meta: dict, *, check_only: bool = False) -> None:
        """:meth:`_put_meta` for the record of any home."""
        from hermes_cli.kanban_linear_transport import TransportRefused
        if "/" not in home:
            return self._put_meta(iid, home, meta, check_only=check_only)
        if len(si._chunks(meta["comments"])) > 1:   # author labels of every kind: the record is full before the issue is
            raise TransportRefused(lo.COMMENTS_FULL)
        if check_only:
            return None
        variables = {"input": {"issueId": iid, "url": self._url(home), "title": "kanban card comments",
                               "metadata": {**meta, "comments": si.Index(meta["comments"])}}}
        if self._collect is None:
            self._put_split(variables)
        else:
            self._mutate("AttachmentCreate", variables)
        return None

    def _comment_issue(self: Any, card: str, key: str) -> dict:
        """The issue comment ``key`` is written to. A part that is not in Linear yet is made here, with its record, and
        named in the card's."""
        from hermes_cli.kanban_linear_transport import LinearError, TransportRefused
        parent = self._card_issue(card)
        home, iid = self._comment_home(card, key)
        if home == card:
            return parent
        part = pt.part_of(self.conn, key)
        issue = self._read_retry(lambda: self._issue(iid))
        if (issue is None or self._part_record(issue, home) is None) and pt.is_made(self.conn, card, part):
            raise TransportRefused(f"{MISSING}:{home}")   # somebody removed it or its index: never an empty one instead
        if issue is not None and issue.get("trashed"):   # a person put it there; one only archived is in use
            raise TransportRefused(f"{TRASHED}:{home}")
        if issue is None:
            if self.part_refusal():
                raise TransportRefused(REFUSED)
            if parent["id"] not in self.owned or parent["id"] != self._card_iid(card):
                raise lc.TeamPinViolation("IssueCreate: refused (the parent is not an issue of ours)")
            self.setup()
            if "Done" not in self._states:
                raise TransportRefused("workflow_state_missing:done")
            if not self._mutate("IssueCreate", {"input": {
                    "id": iid, "teamId": self.team_id, "parentId": parent["id"], "stateId": self._states["Done"],
                    "priority": 0, "title": f"{card} · comments, part {part}",
                    "description": f"The comments of card {card} go on here, because its own issue has as many as Linear "
                                   "takes. What you write below reaches the card too."}}):
                raise LinearError("IssueCreate: id exists but is not readable yet")
            self.owned.add(iid)
            issue = self._issue(iid)
        if self._part_record(issue, home) is None:
            self._put_home(iid, home, {"schema": PART_SCHEMA, "task_id": card, "part": part, "comments": {}})
            issue = self._issue(iid)
        meta = self._comment_meta(parent, card)
        if not self._lists(meta, part, iid):
            self._put_meta(parent["id"], card, {**meta, "parts": {**meta.get("parts", {}), str(part): iid}})
        return issue

    @staticmethod
    def _lists(meta: Optional[dict], part: int, iid: Optional[str]) -> bool:
        parts = (meta or {}).get("parts")
        return iid is not None and isinstance(parts, dict) and parts.get(str(part)) == iid

    def _part_listed(self: Any, card: str, key: str) -> bool:
        """Does the card's record name the part comment ``key`` is in? Until it does, the comment is not confirmed."""
        part = pt.part_of(self.conn, key)
        return part == 1 or self._lists(self._meta(self._issue(self._card_iid(card))), part,
                                        self._comment_home(card, key)[1])

    def _part_card(self: Any, n: dict) -> Optional[str]:
        """The card that issue ``n`` is a further part of, by the board's own rows; None for any other issue."""
        found = pt.card_of_issue(self.conn, n["id"])
        return found[0] if found else None

    def _followed(self: Any, n: dict, card: str, rid: str, meta: dict, listed: list) -> Any:
        """What people did to known comments of the card's own issue ``n``; None unless the board has ``person_comments``.
        The same read notes who edited the issue, which a ``person_edits`` board names on what it takes in."""
        if self.person_edits:
            self._note_editor(n, rid)
        return self._comment_changes(n, card, meta, listed) if self.person_comments else None

    def _remote_part(self: Any, n: dict, card: str) -> Any:
        """A changed issue that is a part of ``card``: the comments people wrote there and, on a ``person_comments`` board, what
        they did to known ones. Nothing else of it."""
        from hermes_cli import kanban_linear_in as li, kanban_linear_transport as lt
        listed, changes = self._all_comments(n), None
        if self.person_comments and (at := pt.card_of_issue(self.conn, n["id"])):
            changes = self._comment_changes(n, card, self._comment_record_metadata(n, pt.home(*at)) or {}, listed)
        comments = tuple(li.RemoteComment(c["id"], str(user), c.get("body") or "") for c in listed
                         if (user := (c.get("user") or {}).get("id")) not in (None, self.me))
        return li.RemoteIssue(issue_id=n["id"], workspace_id=self.workspace or "", team_id=self.team_id,
                              updated_at=n.get("updatedAt") or lt.EPOCH, actor="unknown", task_id=card,
                              comments=comments, comments_only=True, comment_changes=changes) \
            if (comments or changes) and cap._state(self.conn, "card", card) else None

    def send_pointers(self: Any) -> None:
        """One comment in each part that has a next one, linking to it. It is no kanban comment: no index names it, and
        inbound passes over what this app wrote. Its id is fixed, so there is only ever one; what fails goes next time."""
        from hermes_cli import kanban_linear_transport as lt
        if self._collect is not None:   # a dry run
            return
        for card, part in pt.pointers_due(self.conn):
            if not pt.pointer_fits(self.conn, card, part):
                pt.set_pointer(self.conn, card, part, "")
                continue
            here = self._card_iid(card) if part == 1 else lt.linear_id(pt.remote_id(self.conn, card, part))
            after = lt.linear_id(pt.remote_id(self.conn, card, part + 1))
            cid = lt.linear_id(str(uuid.uuid5(lo._ID_NS, f"{after}:pointer")))
            try:
                data, err, _ = self._request("PartPointer", _POINTER, {"here": here, "next": after})
                if err or not data.get("here") or not data.get("next"):
                    continue
                self.owned.add(self._scoped(data["here"])["id"])
                self._mutate("CommentCreate", {"input": {
                    "id": cid, "issueId": here,
                    "body": f"The next comments of this card are in part {part + 1}: {self._scoped(data['next'])['url']}"}})
            except (lt.LinearError, lt.TransportRefused, lc.TokenRefused, lc.TokenPaced, OSError):
                continue
            pt.set_pointer(self.conn, card, part, cid)


def size(meta: dict) -> dict:
    """A part's record where only the rest of a request is measured: :meth:`PartWire._put_home` bounds the index."""
    return {**meta, "comments": ""}


def listed(meta: dict) -> dict[int, str]:
    """``{part: issue id}`` as a card's record names them; ValueError when malformed."""
    parts = meta.get("parts", {})
    if not isinstance(parts, dict) or not all(isinstance(i, str) and re.fullmatch(r"[1-9][0-9]*", n) for n, i in parts.items()):
        raise ValueError(f"malformed parts: {len(json.dumps(parts))} characters")
    return {int(n): i for n, i in parts.items()}
