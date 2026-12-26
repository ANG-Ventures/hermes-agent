"""A session's LCM summary tree, cut into the ``lcm`` parts of push batches.

The tree is the size of the transcript, so it is not sent whole at every compaction: a piece holds the rows the copy
does not have yet. LCM numbers its rows upwards and rarely rewrites one; when it did (the digest of the rows already
sent no longer fits), the tree starts again with ``whole`` true.
"""
from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any, Optional

from fabric.contracts import wire

_ID = {"messages": "store_id", "nodes": "node_id"}


def _sent_rows(rows: list[dict[str, Any]], key: str, last: int) -> list[dict[str, Any]]:
    return [row for row in rows if row[key] <= last]


def next_piece(tree: Mapping[str, Any], sent: Optional[Mapping[str, Any]],
               max_bytes: int) -> tuple[Optional[dict[str, Any]], dict[str, Any], bool]:
    """The next ``lcm`` value for *tree* (``export_session_tree``'s answer) when the copy holds *sent*, what the copy
    holds once it is applied, and whether that is all. Messages go first, then the nodes over them, then the payload
    files; the lifecycle row goes with the last piece. The value is None when the copy lacks nothing."""
    if sent is not None and any(
            wire.rows_digest(_sent_rows(tree[part], key, sent[part][0])) != sent[part][1] for part, key in _ID.items()):
        sent = None
    lifecycle = wire.rows_digest([tree["lifecycle"] or {}])
    have = dict(sent) if sent else {"messages": [0, ""], "nodes": [0, ""], "files": [], "lifecycle": ""}
    piece: dict[str, Any] = {"whole": sent is None, "messages": [], "nodes": [], "lifecycle": None, "files": {}}
    size, full = 0, False
    for part, item in _missing(tree, have):
        size += len(json.dumps(item))
        if size > max_bytes and size > len(json.dumps(item)):
            full = True
            break
        if part == "files":
            piece["files"][item[0]] = item[1]
        else:
            piece[part].append(item)
    for part, key in _ID.items():
        last = piece[part][-1][key] if piece[part] else have[part][0]
        have[part] = [last, wire.rows_digest(_sent_rows(tree[part], key, last))]
    have["files"] = [*have["files"], *piece["files"]]
    if not full:
        if have["lifecycle"] != lifecycle:
            piece["lifecycle"], have["lifecycle"] = tree["lifecycle"], lifecycle
        elif sent is not None and not size:
            return None, have, True
    return piece, have, not full


def _missing(tree: Mapping[str, Any], have: Mapping[str, Any]):
    for part, key in _ID.items():
        for row in tree[part]:
            if row[key] > have[part][0]:
                yield part, row
    for name, value in tree["files"].items():
        if name not in have["files"]:
            yield "files", (name, value)
