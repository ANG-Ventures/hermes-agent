"""The transport's half of masked texts (t_1e895c38; the mask is ``kanban_linear_mask``): a local text in the form Linear
is sent it, and back."""
from __future__ import annotations

from typing import TYPE_CHECKING, Any

from hermes_cli import kanban_db_capture as cap, kanban_linear_mask as km, kanban_linear_out as lo
from hermes_cli import kanban_linear_secret_release as sr

if TYPE_CHECKING:
    from hermes_cli.kanban_linear_transport import LinearTransport


class MaskWire:
    """Mixed into ``LinearTransport``."""

    def _wire(self: LinearTransport, card: str, title: Any, body: Any) -> tuple:
        """:meth:`_as_written`, the title as Linear stores one (``lo.title_form``)."""
        title, body = self._as_written(card, title, body)
        return lo.title_form(title), body

    def _as_written(self: LinearTransport, card: str, title: Any, body: Any) -> tuple:
        """The Linear form of a card's local title and body: its recorded masked one (t_1e895c38), else of a card taken
        in from Linear the receipt's text (only the exact receipt-bound staged values, not strings that resemble the
        encoding), else as they are."""
        bound = self._native_text(card)
        if bound is None:
            head, rest = lo.split_body(body)
            form = km.sent_form(self.conn, "card", card, "body", rest)
            return km.sent_form(self.conn, "card", card, "title", title), body if form == rest else head + form
        (staged_title, staged_body), (plain_title, plain_body) = bound
        head, rest = lo.split_body(body)
        return (plain_title if title == staged_title else title,
                head + plain_body if rest == staged_body else body)

    def _unwire(self: LinearTransport, card: str, local: dict, field: str, value: Any) -> Any:
        """The way back: a recorded masked form to its full text, and the receipt's original provider text only while its
        encoding is the local/confirmed value."""
        from hermes_cli import kanban_linear_transport as lt
        bound, head = self._native_text(card), "" if field == "title" else lt._prefix(local.get("body"))
        if head and not head.endswith("\n") and isinstance(value, str) and value.startswith(head + lo.HEADER_GAP):
            head += lo.HEADER_GAP   # as it was glued on
        if bound is None:
            if not isinstance(value, str) or not value.startswith(head):
                return value
            full = km.local_form(self.conn, card, field, value[len(head):], (local.get(field) or "")[len(head):])
            return value if full is None else head + full
        encoded, plain = bound
        i = 0 if field == "title" else 1
        confirmed = lo.confirmed_guard(self.conn, card, field)
        if value == head + plain[i] and (local.get(field) == head + encoded[i]
                                       or confirmed == lo.text_hash(encoded[i])):
            return head + encoded[i]
        return value

    def _outgoing(self: LinearTransport, kind: str, key: str, state: dict) -> dict:
        """t_1e895c38: ``state`` with its texts in the form a send carries (:func:`kanban_linear_mask.outgoing`), for
        egress to judge. A native card's are :meth:`_as_written`'s."""
        if kind == "comment":
            return {**state, "comment": km.outgoing(self.conn, kind, key, "comment", state.get("comment"))}
        if self._native_issue(key) is not None:
            return {**state, **dict(zip(lo.TEXT_FIELDS, self._as_written(key, state.get("title"), state.get("body"))))}
        head, rest = lo.split_body(state.get("body"))
        form = km.outgoing(self.conn, kind, key, "body", rest)
        return {**state, "title": km.outgoing(self.conn, kind, key, "title", state.get("title")),
                "body": state.get("body") if form == rest else head + form}

    def _make_masks(self: LinearTransport, rev: lo.Revision) -> bool:
        """t_1e895c38: record a masked form of every text of the refused ``rev`` that may have one; False: none new."""
        st = rev.payload.get("state")
        if not self.masking or not isinstance(st, dict) or rev.kind == "link" or self._native_issue(
                rev.key if rev.kind == "card" else str(st.get("task_id"))) is not None:
            return False
        texts = {"comment": st.get("body")} if rev.kind == "comment" else lo._text_values(
            {f: st.get(f) for f in lo.TEXT_FIELDS})
        return any([km.make(self.conn, rev.kind, rev.key, f, text) for f, text in texts.items()])

    def _refused_now(self: LinearTransport, rev: lo.Revision) -> str:
        """``refusal`` right before the send of ``rev``. A comment whose last create Linear does not show did not land:
        its form may change again, and must when it shows a value hidden since."""
        from hermes_cli import kanban_linear_transport as lt
        conn = self.conn
        if (conn is not None and rev.kind == "comment" and km.creating(conn, rev.key)
                and self._comment(lt.linear_id(rev.remote_id)) is None):
            km.note_create(conn, rev.key, False)
        return self.refusal(rev)

    def _create_comment(self: LinearTransport, key: str, variables: dict) -> bool:
        """The ``CommentCreate`` of comment ``key``, noted before it: from here on Linear may hold it as it is now."""
        conn = self.conn
        if conn is not None and (self.masking or sr._has(conn, km.HIDDEN)):
            km.note_create(conn, key, True)
        return self._mutate("CommentCreate", variables)

    def _mask_ahead(self: LinearTransport, rev: lo.Revision) -> None:
        """Before the first text of a card is judged in this run, each unsent one that needs a mask gets it: a value
        hidden in a later comment must not leave in the title before it."""
        conn = self.conn
        if conn is None or not self.masking or rev.kind == "link":
            return
        card = rev.key if rev.kind == "card" else str(rev.payload["state"]["task_id"])
        if card in self._masked_ahead:
            return
        self._masked_ahead.add(card)
        for kind, key, _ in lo.unconfirmed(conn, card):
            state = cap._state(conn, kind, key) if kind != "link" else None
            if state:
                self._make_masks(lo.Revision(kind, key, 0, "", lo._payload(kind, key, state)))

    def _carried(self: LinearTransport, rev: lo.Revision) -> str:
        """t_1e895c38: the refusal of a text of ``rev`` that shows a value hidden elsewhere on its card, '' when none."""
        texts = lo._text_values(lo._texts(rev.payload) or {}) if rev.kind == "card" else {}
        if rev.kind == "comment":
            texts = {"comment": (rev.payload.get("state") or {}).get("body")}
        field = next((f for f, text in texts.items()
                      if km.carried(self.conn, rev.kind, rev.key, f, text)), "")
        return f"{rev.kind} {rev.key}: {lo.SECRET_PATTERN_EGRESS}{field}" if field else ""

    def _comment_body(self: LinearTransport, key: str, body: Any) -> str:
        """The local ``body`` of comment ``key`` as Linear is sent it, judged by egress."""
        from hermes_cli import kanban_linear_transport as lt
        return lt._project("comment", km.sent_form(self.conn, "comment", key, "comment", body), self.real_text,
                        released=self._released("comment", key))

    def _wired(self: LinearTransport, rev: lo.Revision) -> lo.Revision:
        """``rev`` with its texts in the form a send carries (:meth:`_outgoing`): what egress judges."""
        st = rev.payload.get("state")
        if not isinstance(st, dict) or rev.kind == "link":
            return rev
        if rev.kind == "card":
            form = self._outgoing(rev.kind, rev.key, {f: st.get(f) for f in lo.TEXT_FIELDS})
        else:
            form = {"body": self._outgoing(rev.kind, rev.key, {"comment": st.get("body")})["comment"]}
        masked = {} if rev.kind == "card" and self._native_issue(rev.key) is not None else form
        for field, text in masked.items():
            if text != st.get(field):
                self.secret_texts[(rev.kind, rev.key, field if rev.kind == "card" else "comment")] = km.MASKED
        return lo.Revision(rev.kind, rev.key, rev.generation, rev.remote_id, {**rev.payload, "state": {**st, **form}})
