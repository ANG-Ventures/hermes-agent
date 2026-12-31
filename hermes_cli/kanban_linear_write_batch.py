"""The transport's write requests of one batch, and what a limit of Linear on one issue's comments ends (t_721ce4c3).

Linear takes 2,000 comments on an issue and 200 new ones a minute. When a write request goes over either, it names the
first comment that did and undoes the request. The comments of that issue then wait for a later run; everything else of the
request goes again without them, once.

And the receipt of a large board's issue write (``kanban_linear_out_issue_ack``: what Linear answered it holds) beside a
later read of the issue. Reads lag writes, at times by more than a read-back waits (``READ_DELAYS``), so a read that differs is
a person's only when it is not older than the write (t_c1caab00).
"""
from __future__ import annotations

import json
import re
from collections import deque
from datetime import datetime
from typing import Any, Optional

from hermes_cli import kanban_linear_in as li, kanban_linear_out as lo, kanban_linear_person as person, kanban_linear_quota as lq

_FULL_ERROR, _RATE_ERROR = re.compile(r"maximum of \d+ comments"), re.compile(r"rate ?limit")   # Linear's own words


def mutation_order(queued: list, *, large: bool = False) -> list:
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


class WriteBatch:
    """Mixed into ``LinearTransport``. ``turned_away``: the indexes in the last batch of the comments and links that the
    refused title or body of their card stopped, with nothing of them queued (t_96dcb9ca). ``put_back_refused``: of the
    comments of ours that Linear refuses, for the input or for a permission, to put back over a person's edit
    (t_5ec46d74). ``priority_taken``: of the cards whose priority Linear said it took (t_989554ba)."""

    turned_away: set
    put_back_refused: set
    priority_taken: set

    def _behind(self: Any, issue: dict, ack: Optional[tuple]) -> bool:
        """``issue`` was read from before our last accepted write of it, so it says nothing of what Linear holds now. Never
        one that shows the write: whatever its date, a card is not kept waiting for that. Nor one ``li.BEHIND_WITHIN``
        after the write: the wait ends. A board that is not large keeps no receipt, only the date of the write (t_e67f0ca8)."""
        if self.large and (not ack or self._issue_tuple(issue) == ack[:4]):
            return False
        return self._before_write(issue["id"], issue.get("updatedAt"))

    def _before_write(self: Any, iid: str, at: Optional[str]) -> bool:
        written = li.written_at(self.conn, iid)
        return bool(at) and at < written and lq.now() - datetime.fromisoformat(written).timestamp() < li.BEHIND_WITHIN

    def _date_written(self: Any, iid: Optional[str], node: Any) -> None:
        if iid and not self.person_edits and isinstance(node, dict) and node.get("id") == iid:   # there ``person.judge`` decides
            with lo._txn(self.conn):
                li.mark_written(self.conn, iid, node.get("updatedAt"))

    def read_late(self: Any, rev: lo.Revision, remote: Optional[dict]) -> bool:
        """``remote``, a read of the card ``rev`` on a board without receipts, is from before our last write of its issue."""
        return not self.large and rev.kind == "card" and self._before_write(
            self._card_iid(rev.key), getattr(remote, "updated_at", ""))

    def _record_digest(self: Any, meta: dict) -> str:
        """What our record says of the card, without its comments and links."""
        card = {"body" if k == "src" else k: v for k, v in (meta.get("card") or {}).items()}   # as sent: ``lt._WIRE_BODY``
        return self._exact(json.dumps([card, meta.get("native_kept")], sort_keys=True))

    def _put_card(self: Any, iid: str, card: str, meta: dict) -> None:
        self.record_sent[iid] = self._record_digest(meta)
        self._put_meta(iid, card, meta)
        if self._collect is None:   # else :meth:`_write_batch` sends it
            self._record_taken(iid, meta)

    def _record_taken(self: Any, iid: str, meta: dict) -> None:
        """t_2390def5: Linear accepted the record ``meta``. When it is the one just sent for the card, the card waits for it
        from now on, so also when no read-back tells (:meth:`awaited`). Not when only a comment or link of the card is sent: its
        record is then the one from before, or the first."""
        if not self.large and not self.person_edits and self.record_sent.get(iid) == self._record_digest(meta) and (
                "card", self._sent("card", key=meta["task_id"])) in self._expect:
            with lo._txn(self.conn):
                li.await_record(self.conn, iid, self.record_sent[iid], "unread")

    def _record_behind(self: Any, iid: str, meta: dict) -> bool:
        """The issue waits for a record of ours, and ``meta`` is another one: it says nothing of whose the state is. Not for the
        read-back of the send itself (``record_sent``), which ``lo._own_write_unseen`` judges."""
        record, waits, _ = li.awaited_record(self.conn, iid)
        return waits and iid not in self.record_sent and record != self._record_digest(meta)

    def awaited(self: Any, rev: lo.Revision, remote: Optional[dict], comments: Any) -> Optional[tuple[str, str]]:
        """t_e67f0ca8: the decision on a card that waits for Linear to show our last write. Until it does nothing is sent: a
        send would be judged against the record from before that write, and written over a person's undo or our own index.
        None: it waits for nothing, or no longer."""
        iid = self._card_iid(rev.key)
        record, waits, unread = li.awaited_record(self.conn, iid) if iid else ("", False, False)
        if not record:
            return None
        landed = getattr(remote, "record_seen", None) == (iid, record) and not self.read_late(rev, remote)
        if waits and not landed:
            return lo.PENDING, person.BEHIND
        with lo._txn(self.conn):
            li.end_wait(self.conn, iid)
            if landed and not unread:   # so what we sent is the baseline: one from before it is a person's undo
                self.conn.execute("UPDATE kanban_linear_out_text SET hash = sent_hash, sent_hash = NULL "
                                  "WHERE card = ? AND sent_hash IS NOT NULL", (rev.key,))
        if landed and unread:   # nothing says what the issue took: the card is judged as one that never waited
            return None
        if remote is None or remote.get("status_request") or lo._matches(remote, rev.payload, lo._loose(self.conn, rev)):
            return None
        held = person.edits(self.conn, rev, remote) if landed else []
        if landed and not held:
            return None
        lo._hold(self.conn, rev, remote, why := lo._hold_reason(rev, remote, held), comments)
        return lo.CONFLICT, why.partition(" ")[0]

    def _receipt_facts(self: Any, issue: dict, ack: tuple) -> dict:
        """``ack_changes``: the guarded fields a person changed since our write. Never the status: one off the receipt is
        :meth:`_status_request`'s to judge, as on a card without a receipt."""
        behind, actual = self._behind(issue, ack), self._issue_tuple(issue)
        got = actual or (None,) * 4
        changes = [] if behind else [f for f, i in (("title", 0), ("body", 1), ("priority", 3)) if got[i] != ack[i]]
        return {"ack_issue": issue["id"], "ack_changes": changes, "ack_observed": actual, **({"ack_behind": True} if behind else {})}

    def _receipt_now(self: Any, issue: Optional[dict], ack: tuple, meta: Optional[dict], rev: lo.Revision) -> Optional[tuple]:
        """The receipt with the status Linear has now, for a send over it. None: another field is off it, nothing says what
        Linear has, or a person's move is not decided yet (it may have come after the read the send was decided on)."""
        live = issue and not self._behind(issue, ack) and self._issue_tuple(issue)
        if not live or (live[0], live[1], live[3]) != (ack[0], ack[1], ack[3]):
            return None
        asked = self._status_request(issue, meta or {}, rev.payload["state"]["status"])
        return (*live, ack[4]) if asked in (None, lo.write_back(self.conn, rev.key)) else None

    def _status_request(self: Any, issue: dict, meta: dict, local: Any) -> Optional[str]:
        """A native state off both the last projection and the local target is a request."""
        live = self._native_values(issue)[0]
        prior = (meta.get("card") or {}).get("status")
        # Native intake retains the person's workflow: the state it was taken in with is no request, a later one is.
        # The claim door still requires the actual state to match local execution.
        kept = meta.get("native_kept") if meta.get("native") == issue.get("id") else None
        baseline = (kept or {}).get("status", str(prior).capitalize())
        if not isinstance(live, str) or not live.strip():
            return "unknown"
        ack = self._issue_ack(issue["id"]) if self.large else None
        if live == str(local).capitalize() or self._behind(issue, ack) or self._record_behind(issue["id"], meta):
            return None
        if ack and live != ack[2]:
            return live   # moved since our write, also when it is back on what the older record has
        if ack and "stateId" in ack[4].split():
            return None   # our own later split write, before attachment publication
        return None if live == baseline else live

    def _note_turned_away(self: Any, i: int, rev: lo.Revision, exc: Exception, start: int) -> None:
        code, queued = getattr(exc, "code", ""), len(self._collect) > start   # the code of a TransportRefused
        if rev.kind != "card" and not queued and code.startswith("egress:") and code.rpartition(":")[2] in lo.TEXT_FIELDS:
            self.turned_away.add(i)

    @staticmethod
    def comment_limited(reason: str) -> str:
        """``lo.COMMENTS_FULL`` or ``lo.COMMENTS_WAIT`` when a limit of its issue refused the comment, else ''."""
        code = reason.partition(": ")[2]
        return code if code in (lo.COMMENTS_FULL, lo.COMMENTS_WAIT) else ""

    @staticmethod
    def _limited_comments(queued: list, named: list, unsent: list, err: str, undone: bool) -> dict:
        """``{index in queued: code}`` of the comment creates that end here because a limit of their issue refused the
        ``named`` one: that one, and when Linear undid the request (it then names only the first) the other creates of
        the issue in ``unsent``. Those before the first one past the issue's maximum had room and stay."""
        named = [n for n in named if queued[n][0] == "CommentCreate"]
        code = lo.COMMENTS_WAIT if _RATE_ERROR.search(err) else lo.COMMENTS_FULL if _FULL_ERROR.search(err) else ""
        if not named or not code:
            return {}
        if not undone:
            return dict.fromkeys(named, code)
        issue, first = queued[named[0]][1]["input"]["issueId"], unsent.index(named[0])
        return {n: code for at, n in enumerate(unsent) if (at >= first or code == lo.COMMENTS_WAIT)
                and queued[n][0] == "CommentCreate" and queued[n][1]["input"]["issueId"] == issue}

    def _write_batch(self: Any, revs: list, failed: dict, owners: list, queued: list) -> bool:
        if not queued:
            return False
        queued, owners, order = self._split_records(queued, owners, mutation_order(queued, large=self.large))
        requests = deque(self._write_requests(queued, order))
        while requests:
            op, doc, variables, alias_of = requests.popleft()
            data, err, paths = self._request(op, doc, variables)
            unsent = [*alias_of.values(), *(n for request in requests for n in request[3].values())]
            limited = self._limited_comments(queued, [alias_of[a] for a in alias_of if a in paths], unsent, err, not data)
            for n, code in limited.items():
                failed.setdefault(owners[n], f"comment {revs[owners[n]].key}: {code}")
            if limited and not data:   # undone: the rest goes again
                unsent = [n for n in unsent if n not in limited]
                requests = deque(self._write_requests(queued, unsent) if unsent else ())
                continue
            if self.large or self.person_edits:
                err, paths = self._not_applied(op, data, err, paths, alias_of)
            for alias, n in alias_of.items():
                if queued[n][0] == "IssueUpdate" and "stateId" in queued[n][1]["input"] and (
                        (data or {}).get(alias) or {}).get("success") is True:
                    with lo._txn(self.conn):   # it was for this one write, whatever becomes of the record or the read-back
                        lo.spend_write_back(self.conn, revs[owners[n]].key)
                if not err:   # W7: any error may have rolled back this request
                    self._keep_stored(*queued[n], reply := (data or {}).get(alias))
                    if queued[n][0] == "IssueUpdate" and "priority" in queued[n][1]["input"] and (reply or {}).get("success") is True:
                        self.priority_taken.add(owners[n])
                    if queued[n][0] == "AttachmentCreate" and (reply or {}).get("success") is True:
                        self._record_taken(queued[n][1]["input"]["issueId"], queued[n][1]["input"]["metadata"])
                if alias in paths:
                    self._name_failed(revs, failed, owners, queued, n)
                    if queued[n][0] == "CommentUpdate" and alias in self.refused:
                        self.put_back_refused.add(owners[n])
            if err:
                # Don't send later chunks built on this one's possibly unapplied writes. Read back what landed.
                return True
        return False

    @staticmethod
    def _not_applied(op: str, data: Any, err: str, paths: Any, alias_of: dict) -> tuple:
        """A large or ``person_edits`` board's ``(err, paths)``: missing or unsuccessful results cannot be prerequisites
        for a later chunk, nor a baseline."""
        if err:
            return err, paths if op == "WriteBatch" else set(alias_of)
        unsuccessful = {a for a in alias_of if not isinstance(data.get(a), dict) or data[a].get("success") is not True}
        return ("mutation not applied", unsuccessful) if unsuccessful else (err, paths)

    @staticmethod
    def _name_failed(revs: list, failed: dict, owners: list, queued: list, n: int) -> None:
        """Write ``n`` failed: so did its revision, and with an issue's record every revision that writes the record."""
        mine = {owners[n]} if queued[n][0] != "AttachmentCreate" else {
            owners[m] for m, (op, v) in enumerate(queued)
            if op == "AttachmentCreate" and v["input"]["issueId"] == queued[n][1]["input"]["issueId"]}
        for i in mine:
            failed.setdefault(i, f"{revs[i].kind} {revs[i].key}: {queued[n][0]} not applied")
