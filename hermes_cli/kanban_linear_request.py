"""The transport's one network request, its pauses, and the replies that are kept instead of asked for again (t_bffe6909).

A request refused for the hourly quota is not repeated here: :class:`QuotaPaced`, and nobody sends until then. The viewer
reply and the team's workflow states are kept for the process (``kanban_linear_transport._MEMO``) and for the next one.
"""
from __future__ import annotations

import hashlib
import math
import time
from typing import Any, Optional

from hermes_cli import kanban_linear_quota as lq, kanban_linear_switch as lsw, linear_client as lc


class LinearError(RuntimeError):
    """A request had no usable answer (transport failure, HTTP error, GraphQL error): the outcome is unknown."""


class QuotaPaced(LinearError):
    """Nothing is sent before ``until`` (epoch seconds): Linear refused a whole request, or too little of the hourly
    quota is left for this caller. The revisions stay pending and a later run goes on with them."""

    code = lq.PACED

    def __init__(self, until: float, quota: lq.Quota) -> None:
        self.until, self.quota = until, quota
        self.detail = f"until {time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(math.ceil(until)))}"
        super().__init__(f"{self.code}: {self.detail}")


class Requests:
    """Mixed into ``LinearTransport``."""

    board: Optional[str] = None   # whose requests these are, for the switch (kanban_linear_switch.off_for)
    reserve = 0.0   # the share of the quota this caller leaves (kanban_linear_quota)
    waits: bool   # sleep and ask again when one operation's own limit refuses it; a claim or an inline verb does not
    quota_paced: Optional[QuotaPaced] = None   # why the last request was not sent
    refused: frozenset = frozenset()   # what the last request's reply refused for good (``linear_client.Reply.refused``)

    def _init_requests(self: Any, token_source: Any, team_id: str) -> None:
        self.quota = lq.Quota(token_source)
        self._team_file = lq.SharedFile(token_source, "linear-states",
                                        f"-{hashlib.sha256(team_id.encode('utf-8')).hexdigest()[:16]}")

    def _memo(self: Any, what: str, op: str, variables: dict) -> dict:
        """The reply of a read that only depends on the token (Viewer, Team), once per process and token, or as another
        process kept it (:meth:`_kept`). Only a clean reply that carries its object is kept: an error or a null
        ``viewer`` / ``team`` is read again."""
        self._refuse_when_off(op)
        if self.token is None:
            self.token = self.token_source()
        data = self._known(what) or self._kept(what)
        if data is None:
            data, err = self._call(op, variables)
            if self.token is not None and not err and data.get(what.partition(":")[0]):
                self._keep(what, data)   # an auth failure dropped the token: nothing is kept for it
        return data

    def _known(self: Any, what: str) -> Optional[dict]:
        from hermes_cli import kanban_linear_transport as lt
        got = lt._MEMO.get((self.post, self.token, what))
        return got if got and lq.fresh(got) else None

    def _kept(self: Any, what: str) -> Optional[dict]:
        """What another process keeps: the viewer reply of this very token, or this team's workflow states."""
        from hermes_cli import kanban_linear_transport as lt
        if what == "viewer":
            got = getattr(self.token_source, "viewer", lambda _token: None)(self.token)
            if not (got and got.get("viewer")):
                return None
        else:
            got = self._team_file.read()
            team = got.get("team")
            if not ("at" in got and lq.fresh(got) and isinstance(team, dict) and team.get("id") == self.team_id):
                return None
        lt._MEMO[(self.post, self.token, what)] = got
        return got

    def _keep(self: Any, what: str, data: dict) -> None:
        from hermes_cli import kanban_linear_transport as lt
        if what == "viewer":
            getattr(self.token_source, "keep_viewer", lambda _token, _reply: None)(self.token, data)
        else:
            data = {"team": data["team"], "at": lq.now()}
            self._team_file.change(**data)
        lt._MEMO[(self.post, self.token, what)] = data

    def _refuse_when_off(self: Any, op: str) -> None:
        """Before a login and before every request: ``linear-off`` may have been thrown since the last one."""
        if lsw.off_for(self.board, self.team_id, self.namespace):
            raise LinearError(f"{op}: not sent, Linear is switched off")

    # --- the hourly quota (t_bffe6909) ---------------------------------------------------------------------------
    def _check_quota(self: Any, reserve: float) -> None:
        until = self.quota.wait_until(reserve)
        self.quota_paced = QuotaPaced(until, self.quota) if until else None
        if self.quota_paced:
            raise self.quota_paced

    def quota_hold(self: Any) -> str:
        """Asked before each batch: why this caller sends nothing more now, '' when it may."""
        try:
            self._check_quota(self.reserve)
        except QuotaPaced as exc:
            return str(exc)
        return ""

    def _request(self: Any, op: str, doc: str, variables: dict) -> tuple[dict, str, frozenset]:
        """The one network request: ``(data, lower-cased error text, first path element of every error)``.
        :class:`QuotaPaced`, with nothing slept: Linear refuses requests as a whole now, or did so to this one."""
        from hermes_cli import kanban_linear_transport as lt
        self.refused = frozenset()
        self._check_quota(0.0)
        if self.verify_creator:   # t_b4f6da79: the issue node's creator (``... creator { id } state {``) only
            doc = doc.replace(lt._ISSUE_CREATOR, lt._ISSUE_CREATOR_VERIFIED)
        if self.person_comments:
            doc, variables = self._own_comments_too(doc, variables)
        variables = self._wire_variables(variables)
        for _ in range(3):
            self._refuse_when_off(op)
            if self.token is None:
                self.token = self.token_source()
            try:
                r = lc.graphql(self._post if self.large else self.post, lt.LINEAR_API_URL, self.token,
                               op, doc, variables, 30.0)
            except lt.TransportRefused:
                raise
            except Exception as exc:  # health: allow BLE001 -- whatever broke the post, no reply came: the outcome is unknown
                raise LinearError(f"{op}: no reply ({type(exc).__name__})") from None
            self.quota.note(r.headers)
            if 300 <= r.status < 400:
                raise LinearError(f"{op}: redirect refused")
            self.refused = r.refused
            # On a ``person_edits`` board a permission that one write lacks is that write's refusal, not the token's.
            if r.auth_failed and not (self.person_edits and r.data is not None and r.paths and r.paths == r.refused
                                      and lt.is_mutation(doc)):
                drop = getattr(self.token_source, "invalidate", None)
                if drop is not None:
                    drop(self.token)   # a cached token Linear refused is never used again, nor its viewer reply
                lt._MEMO.pop((self.post, self.token, "viewer"), None)
                self.token = None
                raise LinearError(f"{op}: auth failed")
            # A limit that names an alias is on that write alone (t_721ce4c3): the same batch again only spends more of it.
            if r.limited and not (r.data is not None and r.paths and lt.is_mutation(doc)):
                if "x-ratelimit-endpoint-name" not in r.headers and not r.paths:   # else one operation's own limit
                    self.quota_paced = QuotaPaced(self.quota.refused(r.headers), self.quota)
                    raise self.quota_paced
                if not self.waits:
                    break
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

    def _all_comments(self: Any, n: dict) -> list:
        """What others wrote on the issue, paged to the end: an issue counts as read only with all of it read."""
        from hermes_cli.kanban_linear_transport import POLL_COMMENTS
        conn_ = n.get("comments") or {}
        nodes = list(conn_.get("nodes") or [])
        while (conn_.get("pageInfo") or {}).get("hasNextPage"):
            data, err, _ = self._request("Comments", POLL_COMMENTS, {
                "id": n["id"], "after": conn_["pageInfo"].get("endCursor"), "me": self.me})
            if err or not isinstance(data.get("issue"), dict):
                raise LinearError("Comments: read failed")  # an error is never read as a team move
            conn_ = self._scoped(data["issue"]).get("comments")  # the issue may have moved team meanwhile
            if not isinstance(conn_, dict) or not isinstance(conn_.get("nodes"), list):
                raise LinearError("Comments: read failed")
            nodes += conn_["nodes"]
        return nodes
