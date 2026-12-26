"""The transport's half of the split comment index (t_e4777f23; the format is ``kanban_linear_split_index``).

Above ``LinearTransport._request`` an issue has its record alone, with the whole index in it as a dict. Every reply is
joined to that form here, and every record about to be written is laid out over its attachments here.
"""
from __future__ import annotations

import json
from typing import Any

from hermes_cli import kanban_linear_comment_index as ci, kanban_linear_split_index as si, linear_client as lc
from hermes_cli import kanban_linear_part_wire as pw


class SplitWire:
    """Mixed into ``LinearTransport``; does nothing unless the board's profile is ``split``."""

    split_index = False

    def _init_split(self, on: bool) -> None:
        self.split_index = on
        self._layouts: dict = {}      # record url -> si.Layout
        self._part_cache: dict = {}   # digest -> a decoded part

    def _split_records(self, queued: list, owners: list, order: list) -> tuple[list, list, list]:
        """The writes with every record's index laid out over its attachments, once per write however many comments it
        adds: the parts it needs go right before it, each to a slot no record in Linear can name now."""
        if not self.split_index:
            return queued, owners, order
        from hermes_cli import kanban_linear_transport as lt
        queued, owners, out = list(queued), list(owners), []
        for n in order:
            if queued[n][0] == "AttachmentCreate" and pw.is_record(queued[n][1]["input"]["metadata"]):
                inp = queued[n][1]["input"]
                queued[n] = ("AttachmentCreate", {"input": {**inp, "metadata": pw.encoded(inp["metadata"])}})
            elif queued[n][0] == "AttachmentCreate":
                inp = queued[n][1]["input"]
                url, meta = inp["url"], inp["metadata"]
                empty = {"input": {**inp, "metadata": {**meta, "comments": ""}}}
                room = min(lt.LARGE_METADATA_BYTES - len(json.dumps(empty["input"]["metadata"]).encode()),
                           lt.LARGE_REQUEST_BYTES - lt._request_size("AttachmentCreate", lt.DOCS["AttachmentCreate"], empty))
                try:
                    value, parts = self._layouts.setdefault(url, si.Layout()).write(
                        meta["comments"], lambda text: len(text) <= room)
                except ci.IndexRefused as exc:
                    raise lt.TransportRefused(f"{lt.COMMENT_INDEX_TOO_LARGE} ({exc})") from None
                for slot, text in parts:
                    out.append(len(queued))
                    owners.append(owners[n])
                    queued.append(("AttachmentCreate", {"input": {
                        "issueId": inp["issueId"], "url": si.part_url(url, slot), "title": "kanban card comments",
                        "metadata": {"schema": si.PART_SCHEMA, "task_id": meta["task_id"], "part": text}}}))
                queued[n] = ("AttachmentCreate", {"input": {**inp, "metadata": {**meta, "comments": value}}})
            out.append(n)
        return queued, owners, out

    def _join(self: Any, nodes: list) -> list:
        """An issue's attachments with this board's split record made whole and its parts left out. As they are when a
        part the record names is not among them (a later page, or somebody removed it): the index is then no dict, and
        every reader refuses that card, and only it."""
        from hermes_cli import kanban_linear_transport as lt
        prefix = f"{lt.URL_ROOT}{self.namespace}/"
        self._decode_parts(nodes)
        for record in nodes:
            url = record.get("url") if isinstance(record, dict) else None
            if not isinstance(url, str) or not url.startswith(prefix) or "/" in url[len(prefix):]:
                continue
            meta = record.get("metadata")
            if isinstance(meta, dict) and isinstance(meta.get("comments"), si.Index):   # joined with its page
                nodes = [n for n in nodes if not (isinstance(n, dict) and si.is_part_url(n.get("url"), url))]
                continue
            self._check_record(url, meta, si.is_split)
            at = {n.get("url"): n.get("metadata") for n in nodes if isinstance(n, dict)}

            def part_text(slot: int) -> Any:
                part = at.get(si.part_url(url, slot))
                return part.get("part") if isinstance(part, dict) and part.get("schema") == si.PART_SCHEMA else None

            try:
                got = si.read(meta["comments"], part_text, self._part_cache)
            except ci.IndexRefused as exc:
                raise lt.TransportRefused(f"comment_index_refused: {exc}") from None
            if got is not None:
                meta["comments"] = got[0]
                self._layouts.setdefault(url, si.Layout()).was_read(got[1])
                nodes = [n for n in nodes if not (isinstance(n, dict) and si.is_part_url(n.get("url"), url))]
        return nodes

    def _join_reply(self, data: Any) -> None:
        if isinstance(data, dict):
            for key, value in data.items():
                if key == "attachments" and isinstance(value, dict) and isinstance(value.get("nodes"), list):
                    value["nodes"] = self._join(value["nodes"])
                elif key != "metadata":
                    self._join_reply(value)
        elif isinstance(data, list):
            for value in data:
                self._join_reply(value)

    def _put_split(self, variables: dict) -> None:
        """One record outside a batch, with its parts."""
        from hermes_cli import kanban_linear_transport as lt
        lc.check_team_pin("AttachmentCreate", variables, self.team_id, self.owned, ())
        queued, _, order = self._split_records([("AttachmentCreate", variables)], [0], [0])
        for op, doc, wire, aliases in self._write_requests(queued, order):
            data, err, _ = self._request(op, doc, wire)
            if err or any((data.get(a) or {}).get("success") is not True for a in aliases):
                raise lt.LinearError("AttachmentCreate: not applied")
