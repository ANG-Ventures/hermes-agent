"""A ``comment_floor`` that cannot be read, in the owner-wake state file or in the board's copy of it."""
import asyncio
import json
from pathlib import Path

import pytest

from gateway import kanban_owner_wake as ow
from tests.gateway.test_kanban_owner_wake import _card, _comment, _one_turn, _parked, env
from hermes_cli import kanban_db as kb
from hermes_constants import get_hermes_home


@pytest.mark.parametrize("floor", [{"default": None}, [], None, "fraction"], ids=["value", "list", "null", "fraction"])
@pytest.mark.parametrize("damaged", ["file", "copy", "both", "owed"])
def test_a_damaged_comment_floor_skips_no_unread_comment(env, damaged, floor):  # health: allow F811 -- a pytest fixture
    """Without a floor the next scan took the newest event for it, and the comments not read yet became history."""
    from hermes_cli import kanban_wakes

    tid = _card(env)
    _parked(tid)
    with kb.connect_closing() as conn:
        read = kb.max_event_id(conn)
    _comment(env, tid, "a ruling nobody has read")
    with kb.connect_closing() as conn:
        unread = kb.max_event_id(conn)
    if floor == "fraction":     # Prism 65d88970aa19: cut off, it is the unread comment's own number
        floor = {"default": unread + 0.5}
    saved = {"cursors": {"default": read}, "pending": {}, "comment_floor": floor}
    if damaged == "owed":       # the scan went past the comment, which could not be read
        saved.update(reached={"default": unread}, owed={f"default|{unread}": 1})
    path = Path(get_hermes_home()) / "gateway" / "c.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    if damaged != "copy":       # ``rows``: the file was written with the copy, so the copy counts
        path.write_text(json.dumps({"rows": True, **saved} if damaged == "both" else saved))
    if damaged in ("copy", "both"):
        kanban_wakes.local_owner_checkpoint("default", json.dumps({"rows": True, **saved}))
    state = ow.WakeState(path)
    state.prepare_checkpoint("default")
    assert asyncio.run(ow.tick(env["runner"], now=1000.0, state=state)) == 1
    assert '"a ruling nobody has read"' in _one_turn(env, env["adapter"].handled)


@pytest.mark.parametrize("damaged", ["file", "copy"])
def test_a_damaged_floor_of_one_board_leaves_the_floor_of_another(tmp_path, damaged):
    """Prism e4d88d8ed6b9: a floor ahead of its cursor says which comments are history. Lowered to the cursor, such a
    comment woke the owner and its debounce dropped the unread one after it."""
    from gateway.kanban_owner_wake_away import restore_checkpoint, restore_file

    saved = {"cursors": {"default": 100, "ops": 8}, "pending": {}, "comment_floor": {"default": 101, "ops": None}}
    state = ow.WakeState(tmp_path / "c.json")
    if damaged == "file":
        restore_file(state, saved)
    else:
        restore_file(state, {"cursors": {"default": 100, "ops": 7}, "comment_floor": {"default": 101, "ops": 7}})
        restore_checkpoint(state, saved)
    assert state.comment_floor == {"default": 101, "ops": 8}
