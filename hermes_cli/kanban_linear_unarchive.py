"""Linear archived the issue of a card that is open here: restore the issue before the card is sent or claimed.

A team archives its closed issues by itself some months after they close, and an archived issue is never a complete
claim observation, so a card reopened after that could not be claimed (t_f80c0382). Only our own issue comes back: the one
this board's id map names for the card, in the pinned team, with this card's app-written record on it. An issue in the
trash is archived too, but a person put it there: it stays, and its card is held under that name.
"""
from __future__ import annotations

from typing import Any, Optional

from hermes_cli import kanban_db_capture as cap, kanban_linear_out as lo
from hermes_cli.kanban_linear_request import LinearError, QuotaPaced

ISSUE_ARCHIVED, ISSUE_TRASHED = "issue_archived", "issue_trashed"   # why nothing of an open card is sent or claimed
ISSUE_ID_OPS = ("IssueUpdate", "IssueUnarchive")   # the mutations whose ``id`` is the issue they write


class RestoreArchived:
    """Mixed into ``LinearTransport``."""

    def restore_archived(self: Any, cards: Any) -> dict:
        """Unarchive the issue of each open card of ``cards``: ``{card: why its issue is still archived}``. Every other
        card (closed, excluded, not in Linear, its issue not archived or not readable here) is left out and untouched.
        No request for an issue :meth:`prefetch` has read and found not archived."""
        from hermes_cli.kanban_linear_transport import linear_id
        stays = {}
        for card in dict.fromkeys(cards):
            rid = self._sent("card", key=card)
            status = (cap._state(self.conn, "card", card) or {}).get("status")
            if rid is None or status is None or status in cap._LINEAR_INACTIVE or not lo.included(self.conn, card):
                continue
            why = self._restore(card, linear_id(rid))
            if why:
                stays[card] = f"card {card}: {why}"
        return stays

    def workflow_state(self: Any, card: str, issue_id: str) -> Optional[str]:
        """For hold reconciliation only, not a claim observation. An archived issue shows no state: it is restored."""
        seen = self._observe(issue_id, workflow_only=True)
        if seen.reason == ISSUE_ARCHIVED and not self.restore_archived([card]):
            seen = self._observe(issue_id, workflow_only=True)
        return seen.state_name

    def _sim_IssueUnarchive(self: Any, v: dict) -> tuple[dict, str]:   # a dry run: a real one is never in a batch
        self._sim_issue(v["id"])["archivedAt"] = None
        return {"issueUnarchive": {"success": True}}, ""

    def _restore(self: Any, card: str, iid: str) -> str:
        from hermes_cli.kanban_linear_transport import TransportRefused
        try:
            issue = self._issue(iid)
        except TransportRefused:
            return ""   # another team's: the send and the claim refuse it by name
        if issue is None or issue.get("archivedAt") is None:
            return ""
        if issue.get("trashed"):
            return ISSUE_TRASHED
        try:
            self._verify_link_source(issue, card)
        except TransportRefused as exc:
            return f"{ISSUE_ARCHIVED}: {exc.code}"
        why = ISSUE_ARCHIVED
        try:
            self._mutate("IssueUnarchive", {"id": iid})
        except QuotaPaced:
            raise   # nothing may be sent now, the read below neither: the caller names the quota and asks again later
        except LinearError as exc:
            why = f"{ISSUE_ARCHIVED}: {exc}"   # a lost reply, or another process was first: the read below decides
        pre, self._pre = self._pre, None   # the batch's copy is from before
        try:
            issue = self._read_retry(lambda: self._issue(iid), lambda i: i is not None and i.get("archivedAt") is None)
        except QuotaPaced:
            raise
        except (LinearError, TransportRefused):
            return why
        finally:
            self._pre = pre
        if issue is None or issue.get("archivedAt") is not None:
            return why
        if pre is not None:
            pre["issue"][iid] = issue
        return ""
