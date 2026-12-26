"""A session comes to this computer from the central copy: the pull that a move begins with (fabric spec v2.1, 4.2).

``pull_session`` makes the copy's conversation this store's whole record of the session, summary tree included, and
then notes the position it was read at. The sync loop reads that note (``pulled``): the first push of the new epoch names it
as the copy its history was built on, which the receiver asks of an epoch that starts on a history it holds.

The caller holds the session's lease at the new epoch before it pulls, and binds no engine to the session until the
pull has returned.
"""
from __future__ import annotations

import json
import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Optional

from fabric.contracts import wire
from persistence.core.admin import AdminUnsupported
from persistence_assembly import open_profile_repair, profile_scope

#: In a profile home, beside its state.db: session id -> the ``copy_position`` its history here was imported at.
PULLED_FILE = "fabric-pulled.json"


def _read(home: Path) -> dict[str, Any]:
    try:
        return json.loads((home / PULLED_FILE).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}


def pulled(home: Path, session_id: str) -> Optional[Mapping[str, Any]]:
    """The position *session_id*'s history in *home* was imported at; None for a session that was not pulled."""
    return _read(home).get(session_id)


def _note(home: Path, session_id: str, position: Mapping[str, Any]) -> None:
    fresh = home / (PULLED_FILE + ".new")
    fresh.write_text(json.dumps({**_read(home), session_id: position}), encoding="utf-8")
    os.replace(fresh, home / PULLED_FILE)


def pull_session(home: Path, copy: Mapping[str, Any], *, profile_name: str) -> Mapping[str, Any]:
    """Import *copy* (the receiver's answer to ``session``, ``CentralReads.pull``'s value) into *home*; the position
    it was read at. The rows and usage an earlier stay of the session left in *home* are replaced: the copy is the
    conversation. The session row itself stays, with what hangs on it here (child sessions, bindings). A copy with a
    summary tree needs *home*'s ``lcm.db`` to exist (the engine makes it when it is first opened)."""
    session_id, position, tree = copy["session"]["id"], copy["position"], copy.get("lcm")
    admin = open_profile_repair(profile_scope(home=home), read_only=False)
    if isinstance(admin, AdminUnsupported):
        raise ValueError(f"{home}: the {admin.backend_kind} store takes no moved session")
    messages = [wire.row_from_wire(row) for row in copy["messages"]]
    payload = {name: value for name, value in copy.items() if name not in ("position", "lcm")}
    payload.update(session=wire.row_from_wire(copy["session"]), messages=messages,
                   usage=[wire.row_from_wire(row) for row in copy.get("usage") or ()])
    if tree is not None or (home / "lcm.db").exists():
        from plugins.context_engine.lcm.session_move import import_session_tree, renumber_live_summaries

        def rows(numbers: dict[int, int]) -> None:
            payload["messages"] = renumber_live_summaries(messages, numbers)
            admin.import_moved_session(payload, profile_name=profile_name, replace=True)
        # A copy with no tree still takes the place of one an earlier stay left here. The tree is committed after
        # the rows are: rows the store refuses leave the old rows with the tree their headings name.
        tree = tree or {"messages": [], "nodes": [], "lifecycle": None, "files": {}}
        import_session_tree(home / "lcm.db", home / "lcm-large-outputs", {"session_id": session_id, **tree}, then=rows)
    else:
        admin.import_moved_session(payload, profile_name=profile_name, replace=True)
    _note(home, session_id, position)   # after the rows: until it is there the loop holds the session back
    return position
