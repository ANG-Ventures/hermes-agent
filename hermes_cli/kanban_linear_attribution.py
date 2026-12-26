"""``linear-sync --attribution-upgrade``: the transport's half (t_d94d416c). Mixed into ``LinearTransport``."""
from __future__ import annotations

from typing import Any, Callable

from hermes_cli import kanban_db_capture as cap, kanban_linear_out as lo, kanban_linear_parts as pt


class AttributionUpgrade:
    def attribution_cards(self: Any) -> list:
        """t_d94d416c: ``[(card, [comment keys])]``, every mapped comment of every included card, grouped so the
        upgrade writes each card's record once (sorted; an excluded card's comments are neither read nor attributed).
        The comments of a card's further part (kanban_linear_parts) are a group of their own."""
        cards: dict = {}
        for (key,) in self.conn.execute("SELECT key FROM kanban_linear_out_sent WHERE kind='comment'"):
            local = cap._state(self.conn, "comment", key)
            if local is not None and lo.included(self.conn, local["task_id"]):
                cards.setdefault((local["task_id"], pt.part_of(self.conn, key)), []).append(key)
        return [(card, sorted(keys, key=int)) for (card, _), keys in sorted(cards.items())]

    def _issue_comments(self: Any, iid: str) -> dict:
        """Every comment of the issue ``iid``, paged (100 a request) through the scoped ``Comments`` read: id -> node."""
        from hermes_cli import kanban_linear_transport as lt
        def fetch(after):
            data, err, _ = self._request("Comments", lt.DOCS["Comments"], {"id": iid, "after": after})
            node = data.get("issue")
            if err or not isinstance(node, dict) or node.get("id") != iid:
                raise lt.LinearError("attribution: comment listing read failed")
            return self._scoped(node).get("comments")

        return {n.get("id"): n for n in self._recovery_page(fetch)}

    def _attribution_secret(self: Any, key: str, local: dict) -> str:
        """E1 for the upgrade: the remembered or fresh secret_pattern refusal of the comment's body or author label
        ('' when none). A fresh one is written down, so a process whose redactor does not know the value still
        refuses it. Only the code is returned, never the label."""
        from hermes_cli import kanban_linear_transport as lt
        rev = lo.Revision("comment", key, 0, "", lo._payload("comment", key, local))
        texts = {"comment": local.get("body"), "author": local.get("author")}
        held = lo._secret_remembered(self.conn, rev, texts)
        if held:
            return held.rpartition(": ")[2]
        try:
            released = self._released("comment", key)
            lt._project("comment", local.get("body"), self.real_text, released=released)
            lt.attribution(local.get("author"), local.get("created_at"), released)
        except lt.TransportRefused as exc:
            lo._secret_remember(self.conn, rev, texts, f"comment {key}: {exc.code}")
            return exc.code
        return ""

    def _upgrade_wanted(self: Any, card: str, keys: list, refused: dict) -> dict:
        """``{key: (comment id, body, attribution)}`` of the comments the board vouches for; the others go to ``refused``."""
        from hermes_cli import kanban_linear_transport as lt
        want = {}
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
            want[key] = (lt.linear_id(rid), lt._project("comment", local["body"], self.real_text, released=released),
                         lt.attribution(local["author"], local["created_at"], released))
        return want

    def upgrade_attribution(self: Any, card: str, keys: list, before_write: Callable[[list], None]) -> tuple:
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
        from hermes_cli import kanban_linear_transport as lt
        if not self.attribution:   # the board's comment_attribution approval for this destination, whatever the caller
            raise lt.TransportRefused("attribution_not_approved")
        if not lo.recoverable_task_id(card):
            raise lt.TransportRefused(lo.CARD_ID)
        if not lo.included(self.conn, card):
            raise lt.TransportRefused(f"card_excluded:{card}")
        card_rid = self._sent("card", key=card)
        if card_rid is None:
            raise lt.TransportRefused("card_unmapped")
        home, iid = self._comment_home(card, keys[0])
        done, refused = {}, {}
        want = self._upgrade_wanted(card, keys, refused)
        if not want:
            return done, refused
        issue = self._read_retry(lambda: self._issue(iid))
        if issue is None:
            raise lt.TransportRefused("issue_unreadable")
        live = self._issue_comments(iid)
        before = self._comment_record_metadata(issue, home)
        meta = self._home_meta(issue, home)
        index = meta["comments"]
        if not isinstance(before, dict) or before.get("comments") != index:
            raise lt.TransportRefused("comment_attachment_unproven")
        if home == card and meta != self._meta(issue):
            raise lt.TransportRefused("comment_attachment_changed")   # a pending link repair is an ordinary sync's
        writes = {}
        for key, (cid, body, attr) in want.items():
            node, entry = live.get(cid), index.get(key)
            if node is None:
                refused[key] = "comment_unreadable"
            elif not isinstance(node.get("user"), dict) or node["user"].get("id") != self.me:
                refused[key] = "comment_actor_mismatch"
            elif node.get("body") != body:   # exact bytes: string equality on valid UTF-8, no normalization
                refused[key] = "comment_body_mismatch"
            elif lt.entry_is(entry, cid, body, attr):
                done[key] = ("already", lt.comment_record(card, int(key), cid, body, attr))
            elif entry is None:
                refused[key] = "comment_index_missing"   # never created here: an ordinary sync owns that
            elif lt.entry_is(entry, cid, body, None) or lt.legacy_entry(entry, cid):
                writes[key] = lt.comment_entry(cid, body, attr)
            else:
                refused[key] = "comment_index_mismatch"   # unknown shape, another id or other attribution
        if writes:
            # Rewrite the record exactly as read (wire form, card body under src), changing only these entries.
            expected = {**before, "comments": {**index, **writes}}
            self._put_home(iid, home, expected, check_only=True)   # size refusal BEFORE any receipt is dropped
            before_write(sorted(writes, key=int))
            self._put_home(iid, home, expected)
            fresh = self._read_retry(lambda: self._issue(iid))
            after = self._comment_record_metadata(fresh, home) if fresh is not None else None
            again = self._issue_comments(iid)
            if (after != expected or not self._home_proven(fresh, home)
                    or any(not lt.entry_is(after["comments"].get(k), want[k][0], want[k][1], want[k][2])
                           for k in writes)
                    or any(again.get(want[k][0], {}).get("body") != want[k][1]
                           or (again[want[k][0]].get("user") or {}).get("id") != self.me
                           for k in [*writes, *done])):
                raise lt.LinearError("attribution: scoped read-back does not show exactly the upgraded entries")
            for key in writes:
                cid, body, attr = want[key]
                done[key] = ("upgraded", lt.comment_record(card, int(key), cid, body, attr))
        return done, refused
