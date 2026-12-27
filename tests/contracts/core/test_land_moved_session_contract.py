"""``land_moved_session`` and ``moved_sessions_missing``: a session moved in short writes from a store deleted next."""

from __future__ import annotations

import sqlite3
import time
from contextlib import closing
from dataclasses import dataclass
from typing import Any

import pytest

from persistence.core.admin import AdminUnsupported, MoveProgress, MoveSourceUnreadable
from tests.fixtures.storage_seed import seed_messages, seed_session, seed_usage

ROWS = [f"row {n}" for n in range(5)]


@dataclass
class _Move:
    home: Any
    admin: Any
    source: Any
    payload: dict

    def land(self, progress=None, hold_s=1.0, deadline=None):
        return self.admin.land_moved_session(self.source, "child", progress or MoveProgress(), profile_name="p",
                                             hold_s=hold_s, deadline=deadline)

    def put(self, session=None, messages=None, usage=None, **texts):
        """The session at home as the source has it, but for these."""
        self.admin.import_moved_session({
            **self.payload, **texts, "session": {**self.payload["session"], **(session or {})},
            "messages": self.payload["messages"] if messages is None else messages,
            "usage": self.payload["usage"] if usage is None else usage}, profile_name="p")

    def texts(self):
        return [m["content"] for m in self.admin.export_session_for_move("child")["messages"]]

    def missing(self, **kw):
        return self.admin.moved_sessions_missing(self.source, **kw)


@pytest.fixture
def move(backend, scope_a, scope_b):
    """A five-message session with usage and a prompt in one store, and the store it is to be moved to."""
    home, unit = backend.open(scope_a), backend.open(scope_b)
    seed_session(unit, "child", "subagent")
    seed_messages(unit, "child", *({"role": "user", "content": text} for text in ROWS))
    seed_usage(unit, "child", model="m", input_tokens=7)
    unit.sessions.set_system_prompt("child", "the prompt") if hasattr(unit.sessions, "set_system_prompt") else None
    admin = backend.open_profile_repair(scope_a, read_only=False)
    if isinstance(admin, AdminUnsupported):
        pytest.skip("the backend has no physical admin")
    source = backend.open_profile_repair(scope_b, read_only=True)
    return _Move(home, admin, source, source.export_session_for_move("child"))


@pytest.mark.parametrize("remembered", [True, False], ids=["same process", "after a restart"])
def test_a_stopped_move_goes_on_and_nothing_lands_twice(move, remembered):
    seen, progress = [], MoveProgress()
    # CONTRACT: with no time to insert, each write still lands one message; a passed deadline ends the call after one.
    while (outcome := move.land(progress, hold_s=0.0, deadline=time.monotonic())) == "partial":
        seen.append(len(move.texts()))
        assert move.missing()["child"] == f"its message {len(seen) + 1} is not in the session store"
        progress = progress if remembered else MoveProgress()
    assert (outcome, seen, move.texts(), move.missing()) == ("imported", [1, 2, 3, 4], ROWS, {})
    assert move.admin.export_session_for_move("child")["usage"] == [{**move.payload["usage"][0]}]
    # CONTRACT: a repeat finds everything there.
    assert move.land(progress) == move.land() == "present"


_MESSAGES = {
    "content": lambda ms: [{**m, "content": "other"} if n == 2 else m for n, m in enumerate(ms)],
    "reasoning": lambda ms: [{**m, "reasoning": "other"} if n == 2 else m for n, m in enumerate(ms)],
    "finish_reason": lambda ms: [{**m, "finish_reason": "other"} if n == 2 else m for n, m in enumerate(ms)],
    "active": lambda ms: [{**m, "active": 0} if n == 2 else m for n, m in enumerate(ms)],
    "compacted": lambda ms: [{**m, "compacted": 1} if n == 2 else m for n, m in enumerate(ms)],
    "order": lambda ms: [ms[1], ms[0], *ms[2:]],
    "one of two equal": lambda ms: [ms[0], *ms],
}


@pytest.mark.parametrize("change", _MESSAGES)
@pytest.mark.parametrize("rows", [4, 5])
def test_a_message_counts_only_at_its_place_and_with_every_field(move, change, rows):
    move.put(messages=_MESSAGES[change](move.payload["messages"])[:rows])
    before, progress = move.admin.export_session_for_move("child"), MoveProgress()
    # CONTRACT: the resident rows stay as they are, and the answer names the first difference.
    assert move.land(progress) == "differs" and progress.why.startswith("its message ")
    assert move.admin.export_session_for_move("child") == before
    assert move.missing()["child"] == progress.why


@pytest.mark.parametrize("session, texts, why", [
    ({"model": "other"}, {}, "its model differs"), ({"end_reason": "other"}, {}, "its end_reason differs"),
    ({"started_at": 9e9}, {}, "its started_at differs"), ({"last_turn_input_tokens": 9}, {}, "its last_turn_input_tokens differs"),
    ({}, {"system_prompt": "other"}, "its system_prompt_hash differs"), ({}, {"tool_pin": "other"}, "its tool_names differs")])
def test_another_value_in_the_row_is_neither_overwritten_nor_ignored(move, session, texts, why):
    mine = {"model": "m", "end_reason": "done", "last_turn_input_tokens": 5}
    source = {**move.payload, "session": {**move.payload["session"], **mine}, "system_prompt": "the prompt", "tool_pin": "[1]"}
    move.payload = source
    move.source = _Patched(move.source, source)
    move.put(session, **texts)
    progress = MoveProgress()
    assert (move.land(progress), progress.why, move.missing()) == ("differs", why, {"child": why})


class _Patched:
    """The source with its session written over: what the unit's process would have stored."""

    def __init__(self, source, payload):
        store = type(source)(source.db_path, read_only=False)
        store.import_moved_session(payload, profile_name="p", replace=True)
        self.db_path = source.db_path


def test_what_home_set_itself_stays_and_what_it_lacks_arrives(move):
    _Patched(move.source, {**move.payload, "session": {**move.payload["session"], "input_tokens": 7, "output_tokens": 3,
                                                       "ended_at": 5.0, "title": "unit"}, "system_prompt": "the prompt"})
    move.put({"input_tokens": 9, "output_tokens": 1, "title": "mine", "pinned": 1})
    assert "output_tokens" in move.missing()["child"]
    assert move.land() == "imported" and move.missing() == {}
    row = move.admin.export_session_row("child")
    assert {c: row["session"][c] for c in ("input_tokens", "output_tokens", "ended_at", "title", "pinned")} == {
        "input_tokens": 9, "output_tokens": 3, "ended_at": 5.0, "title": "mine", "pinned": 1}
    assert row["system_prompt"] == "the prompt"


@pytest.mark.parametrize("here, outcome", [(None, "imported"), ("other", "differs")])
def test_a_lost_parent_link_is_restored_and_another_one_kept(move, here, outcome):
    for sid in ("parent", "other"):
        seed_session(move.home, sid, "cli")
    _Patched(move.source, {**move.payload, "session": {**move.payload["session"], "parent_session_id": None}})
    _change_store(move.source, "INSERT INTO sessions (id, source, started_at) VALUES ('parent', 'cli', 1.0)")
    _change_store(move.source, "UPDATE sessions SET parent_session_id = 'parent' WHERE id = 'child'")
    move.put({"parent_session_id": here})
    assert (move.land(), bool(move.missing(only={"child"}))) == (outcome, outcome == "differs")
    assert move.admin.export_session_row("child")["session"]["parent_session_id"] == (here or "parent")


@pytest.mark.parametrize("here, outcome, counts", [
    ([{"model": "other", "input_tokens": 11}], "imported", {"m": 7, "other": 11}),
    ([{"input_tokens": 9}], "present", {"m": 9}),
    ([{"input_tokens": 5}], "imported", {"m": 7}),
    ([{"input_tokens": 5, "output_tokens": 4}], "differs", {"m": 5}),
], ids=["another model", "ahead", "behind", "both"])
def test_usage_is_merged_by_bucket_and_never_lowered(move, here, outcome, counts):
    move.put(usage=[{**move.payload["usage"][0], **row} for row in here])
    assert move.land() == outcome
    assert {u["model"]: u["input_tokens"] for u in move.admin.export_session_for_move("child")["usage"]} == counts
    assert bool(move.missing()) is (outcome == "differs")


def test_a_session_continued_here_is_present(move):
    move.put()
    seed_messages(move.home, "child", {"role": "user", "content": "newer"})
    assert (move.land(), move.missing(), move.texts()[-1]) == ("present", {}, "newer")


def _change_store(admin, sql):
    with closing(sqlite3.connect(admin.db_path)) as conn, conn:
        conn.execute(sql)


def _change(move, sql):
    _change_store(move.admin, sql)


@pytest.mark.parametrize("other, outcome, texts", [
    (lambda move: move.land(), "imported", ROWS),
    (lambda move: seed_messages(move.home, "child", {"role": "user", "content": "a turn here"}), "differs", ["row 0", "a turn here"]),
    (lambda move: _change(move, "UPDATE messages SET content = 'X'"), "differs", ["X"]),
    (lambda move: _change(move, "UPDATE messages SET active = 0"), "differs", ["row 0"]),
    (lambda move: _change(move, "UPDATE messages SET compacted = 1, active = 0"), "differs", ["row 0"]),
], ids=["importer", "turn", "rewrite of the same count", "undo", "compaction"])
@pytest.mark.parametrize("when", ["between two calls", "between two writes"])
def test_another_writer_meanwhile(move, monkeypatch, other, outcome, texts, when):
    progress = MoveProgress()
    if when == "between two calls":
        assert move.land(progress, hold_s=0.0, deadline=time.monotonic()) == "partial"
        other(move)
    else:
        calls = []

        def _pause(seconds):  # between two writes, where the store is free
            calls.append(seconds)
            if len(calls) == 1:
                other(move)
        monkeypatch.setattr(time, "sleep", _pause)
    # CONTRACT: rows another importer brought are not written again; to changed rows nothing is appended.
    assert move.land(progress, hold_s=0.0) in (outcome, "present" if outcome == "imported" else outcome)
    assert move.texts() == texts


def test_a_session_deleted_here_is_brought_again_and_a_copy_must_be_empty(move):
    progress = MoveProgress()
    assert move.land(progress) == "imported"
    move.admin.delete_moved_session("child")
    assert move.missing() == {"child": "it is not in the session store"}
    assert (move.land(progress), move.texts()) == ("imported", ROWS)
    assert move.missing(copies=["child"]) == {"child": "the unit wrote to its copy of this session"}
    assert move.missing(only=["another"]) == {}


def test_a_source_that_cannot_be_read_is_not_taken_for_this_store(move):
    move.source.db_path.write_bytes(b"not a database" * 500)
    for call in (move.land, move.missing):
        with pytest.raises(MoveSourceUnreadable):
            call()


def test_an_inline_tool_list_as_long_as_a_hash_is_moved(move):
    """A legacy row holds the list itself; 64 characters do not make it a reference."""
    inline = '["terminal", "read_file", "write_file", "search_files", "patch"]'
    assert len(inline) == 64
    with closing(sqlite3.connect(move.source.db_path)) as conn, conn:
        conn.execute("UPDATE sessions SET tool_names = ? WHERE id = 'child'", (inline,))
    assert (move.land(), move.missing()) == ("imported", {})
    assert move.admin.export_session_for_move("child")["session"]["tool_names"] == inline
    with closing(sqlite3.connect(move.admin.db_path)) as conn, conn:
        conn.execute("UPDATE sessions SET tool_names = NULL WHERE id = 'child'")
    assert "tool_names" in move.missing()["child"]
