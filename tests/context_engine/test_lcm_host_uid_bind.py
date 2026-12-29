"""Rows stored before the host's message ids get theirs on the first resume, and the engine knows the rows it wrote into
the live context itself by id (t_113031bd; ontology A1, slice U3).

Each test drives the real engine, with a restart where a gateway has one.
"""
import json
import logging
import sqlite3
import time
from pathlib import Path

import pytest
from hypothesis import given, strategies as st

from plugins.context_engine.lcm import engine as lcm_engine, reconcile
from plugins.context_engine.lcm.config import LCMConfig
from plugins.context_engine.lcm.engine import LCMEngine
from session_rules.turns import MESSAGE_UID, record_absorbed_message

SID = "s"
MODES = ("content", "shadow", "uid")
TEXT_MATCHERS = ("_reconcile_ingest_cursor_from_store", "_find_reconciled_cursor_for_store_tail",
                 "_tool_call_anchored_replay_cursor", "_compacted_replay_stored_tail_overlap",
                 "_rebind_replay_stored_window_overlap", "_compute_store_id_map_for_messages")


STAMPED = "[Wed 2026-11-11 23:57:30 PST] proceed"


def row(uid, content, role="user", **extra):
    return {"role": role, "content": content, **({MESSAGE_UID: uid} if uid else {}), **extra}


def turns(n, words=""):
    return [row(f"u{i}", f"text {i}{words}", "assistant" if i % 2 else "user") for i in range(n)]


def without_ids(rows):
    return [{k: v for k, v in r.items() if k != MESSAGE_UID} for r in rows]


class Rig:
    """One lcm.db and the engine bound to it."""

    def __init__(self, home: Path):
        self.home, self.engine = home, None
        home.mkdir(parents=True, exist_ok=True)

    def start(self, mode="uid", session_id=SID, **kwargs):
        """A new process: a fresh engine on the same file."""
        self.stop()
        self.engine = LCMEngine(config=LCMConfig(database_path=str(self.home / "lcm.db"), replay_identity=mode,
                                                 **kwargs), hermes_home=str(self.home))
        self.engine.update_model(model="m", context_length=200_000)
        self.engine.on_session_start(session_id, platform="cli", context_length=200_000)
        return self

    def send(self, messages):
        self.engine.ingest([dict(m) for m in messages])
        return self

    def stop(self):
        if self.engine is not None:
            self.engine.shutdown()
            self.engine = None

    def query(self, sql, *args):
        with sqlite3.connect(self.home / "lcm.db") as conn:
            return conn.execute(sql, args).fetchall()

    def ids(self, session_id=SID):
        return [uid for uid, in self.query("SELECT host_uid FROM messages WHERE session_id = ? ORDER BY store_id",
                                           session_id)]


@pytest.fixture
def rig(tmp_path):
    made = []

    def make(name="home"):
        made.append(Rig(tmp_path / name))
        return made[-1]

    yield make
    for one in made:
        one.stop()


def stored_before_the_columns(r, rows):
    """A store from before the ids: these rows, and a schema without the columns, the index and the table."""
    r.start("content").send(without_ids(rows)).stop()
    with sqlite3.connect(r.home / "lcm.db") as conn:
        conn.execute("DROP INDEX idx_msg_host_uid")
        conn.execute("DROP TABLE emitted_rows")
        for column in ("host_uid", "host_absorbed_uids"):
            conn.execute(f"ALTER TABLE messages DROP COLUMN {column}")
    return r


def no_text(monkeypatch):
    def compared(*_, **__):
        raise AssertionError("text was compared")

    for name in TEXT_MATCHERS:
        monkeypatch.setattr(LCMEngine, name, compared)


def test_a_session_from_before_the_columns_is_bound_once_and_then_compares_no_text(rig, monkeypatch):
    live = turns(12)
    r = stored_before_the_columns(rig(), live)
    r.start().send(live)
    assert r.ids() == [m[MESSAGE_UID] for m in live]
    no_text(monkeypatch)
    r.start().send([*live[:5], *live[6:], row("n1", "text 3")])  # a dropped row, and a new one with an old text
    assert r.ids() == [m[MESSAGE_UID] for m in live] + ["n1"]
    r.send([*live, row("n1", "text 3"), row("n2", "later", "assistant")])
    assert r.ids()[-2:] == ["n1", "n2"] and len(r.ids()) == 14


@pytest.mark.parametrize("mode", MODES)
def test_binding_changes_nothing_but_the_ids_and_can_be_undone(rig, mode):
    live = turns(8)
    r = stored_before_the_columns(rig(), live)
    columns = "store_id, session_id, role, content, search_content, tool_calls, timestamp, ingested_at, token_estimate"
    before = r.query(f"SELECT {columns} FROM messages ORDER BY store_id")
    r.start(mode).send([*live, row("n1", "new")])
    assert r.query(f"SELECT {columns} FROM messages ORDER BY store_id")[:8] == before
    assert r.ids() == [m[MESSAGE_UID] for m in live] + ["n1"]
    r.stop()
    undo = reconcile.host_uid.bind.__doc__.split("undone:")[1]
    with sqlite3.connect(r.home / "lcm.db") as conn:
        conn.executescript(undo)
    assert r.ids() == [None] * 8 + ["n1"]
    assert r.query("SELECT key FROM metadata WHERE key LIKE 'host_uid_bound:%'") == []


def worked(*between):
    """A question and two tool calls, which anchor the text matcher, with ``between`` in the middle."""
    def called(n):
        call = [{"id": f"c{n}", "type": "function", "function": {"name": "t", "arguments": "{}"}}]
        return [row(f"a{n}", "", "assistant", tool_calls=call),
                row(f"t{n}", f"result {n}", "tool", tool_call_id=f"c{n}")]
    return [row("q", "question"), *called(1), *between, *called(2)]


def test_a_row_that_is_not_proven_stays_unbound_and_the_session_compares_text(rig, caplog):
    """The store holds "ok" twice and the host once: either could be the row."""
    ok = row("ok", "ok", "assistant")
    r = rig().start("content").send(without_ids(worked(ok, ok))).start().send([*worked(ok), row("n1", "new")])
    assert r.ids() == ["q", "a1", "t1", None, None, "a2", "t2", "n1"]
    assert "replay_identity=uid is refused for session=s" in caplog.text
    r.start().send([*worked(ok), row("n1", "new"), row("n2", "newer", "assistant")])
    assert r.ids()[-2:] == ["n1", "n2"] and len(r.ids()) == 9


def test_a_store_only_row_does_not_hold_a_session_on_text(rig, monkeypatch):
    """The store has a row the host no longer sends. Every live row is bound, so no unknown id can be that row."""
    gone = row("gone", "interim", "assistant")
    r = rig().start("content").send(without_ids(worked(gone))).start().send(worked())
    assert r.ids() == ["q", "a1", "t1", None, "a2", "t2"]
    no_text(monkeypatch)
    r.start().send([*worked(), row("n1", "new")])
    assert r.ids() == ["q", "a1", "t1", None, "a2", "t2", "n1"]


def test_an_unknown_row_before_a_known_one_still_compares_text(rig):
    """The host sends the row again that was missing above. Its stored copy has no id, so its id proves nothing."""
    gone = row("gone", "interim", "assistant")
    r = rig().start("content").send(without_ids(worked(gone))).start().send(worked()).start().send(worked(gone))
    assert r.ids() == ["q", "a1", "t1", "gone", "a2", "t2"]


def test_a_merged_row_stays_unbound(rig):
    """It has two ids and its stored copy could take one, so the other would make it look new."""
    live = turns(5)
    first = dict(live[0])
    record_absorbed_message(first, row("x", "more"))
    first["content"] += "\n\nmore"
    live = [first, *live[1:]]
    r = rig().start("content").send(without_ids(live))
    for _ in range(2):
        r.start().send(live)
    assert r.ids() == [None, "u1", "u2", "u3", "u4"]


def test_bind_fills_null_only_and_gives_no_id_twice(rig):
    r = rig().start().send([row("u1", "one"), row(None, "two"), row(None, "three")])
    store, bind = r.engine._store, reconcile.host_uid.bind
    one, two, three = (i for i, in r.query("SELECT store_id FROM messages ORDER BY store_id"))
    assert bind(store, SID, [(one, "other"), (two, "u1"), (two, "u2"), (three, "u2")]) == 1
    assert bind(store, "elsewhere", [(three, "u3")]) == 0
    assert r.ids() == ["u1", "u2", None]
    assert bind(store, SID, [(three, "u3")]) == 1
    assert store.read_metadata_json(f"host_uid_bound:{SID}") == [two, three]


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("name", ["proven_pairs", "bind", "known", "has_unbound_rows"])
def test_a_failed_binding_changes_nothing(rig, monkeypatch, caplog, mode, name):
    live = turns(6)
    r = rig().start("content").send(without_ids(live)).start(mode)

    def fail(*_, **__):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(reconcile.host_uid, name, fail)
    r.send([*live, row("n1", "new")])
    assert r.ids() == [None] * 6 + ["n1"] and "ingest failed" not in caplog.text
    monkeypatch.undo()


def test_a_binding_that_fails_halfway_is_rolled_back(rig, monkeypatch):
    live = turns(6)
    r = rig().start("content").send(without_ids(live)).start("shadow")
    store, real = r.engine._store, r.engine._store.write_metadata_json

    def fail(keys, *args, **kwargs):
        if keys[0].startswith("host_uid_bound:"):
            raise sqlite3.OperationalError("disk I/O error")
        return real(keys, *args, **kwargs)

    monkeypatch.setattr(store, "write_metadata_json", fail)
    r.send([*live, row("n1", "new")])
    assert r.ids() == [None] * 6 + ["n1"] and not store.connection.in_transaction


@pytest.mark.parametrize("host, stored, fixed, want", [
    ("abc", "abc", {}, {0: 0, 1: 1, 2: 2}),
    ("aok", "aook", {}, {0: 0, 2: 3}),           # one "o" of two
    ("aook", "aook", {}, {0: 0, 1: 1, 2: 2, 3: 3}),
    ("oo", "oo", {}, {0: 0, 1: 1}),
    ("oo", "ooo", {}, {}),
    ("oao", "oxao", {}, {0: 0, 1: 2, 2: 3}),     # each "o" is the only one on its side of "a"
    ("ab", "ba", {}, {}),                        # crossing
    ("ooo", "oooo", {1: 2}, {1: 2, 2: 3}),
    ("", "ab", {}, {}),
])
def test_proven_pairs(host, stored, fixed, want):
    assert reconcile.host_uid.proven_pairs(host, stored, fixed, lambda i, p: host[i] == stored[p]) == want


def test_a_new_row_with_an_old_text_proves_nothing_about_the_rows_before_it(rig):
    """The two live "ok" are the last two stored rows, and "pivot" is new although an older row has its text."""
    texts = ["ok", "ok", "pivot", "ok", "ok"]
    r = rig().start("content").send([row(None, text) for text in texts]).start()
    live = [row("u4", "ok"), row("u5", "ok"), row("n1", "pivot")]
    r.engine._bind_stored_rows(live, live, 2)
    assert r.ids() == [None] * 5


def test_a_row_known_by_id_still_bounds_the_rows_before_it(rig):
    r = rig().start().send([row(None, "ok"), row(None, "ok"), row("k", "known"), row(None, "ok")]).start()
    live = [row("u1", "ok"), row("u2", "ok"), row("k", "known")]
    r.engine._bind_stored_rows(live, live, 2)
    assert r.ids() == ["u1", "u2", "k", None]


def merged_row():
    merged = row("a", "one")
    record_absorbed_message(merged, row("z", "two"))
    merged["content"] += "\n\ntwo"
    return merged


def test_a_row_stored_alone_and_merged_places_only_the_copy_it_is(rig):
    """The first "ok" lies before both copies, the second between them. The live "ok" is the second."""
    ok = row(None, "ok", "assistant")
    r = rig().start().send([ok, row("a", "one"), ok, merged_row()]).start()
    live = [row("u", "ok", "assistant"), merged_row()]
    r.engine._bind_stored_rows(live, live, 2)
    assert r.ids() == [None, "a", None, "a"]


def test_a_row_of_another_id_places_nothing(rig):
    """The stored "pivot" belongs to a message the host dropped, not to the live row with the same text."""
    r = rig().start().send([row(None, "ok"), row("old", "pivot", "assistant"), row(None, "ok")]).start()
    live = [row("u", "ok"), row("p", "pivot", "assistant")]
    r.engine._bind_stored_rows(live, live, 2)
    assert r.ids() == [None, "old", None]


@pytest.mark.parametrize("stored", [["proceed", STAMPED], [STAMPED, "proceed"]])
def test_a_text_the_store_has_with_and_without_a_stamp_is_not_proven(rig, stored):
    """The host renders a stored user row with or without its stamp, so either row may be the live one."""
    done = row("d", "done", "assistant")
    r = rig().start("content").send(without_ids([row(None, stored[0]), done, row(None, stored[1])])).start()
    live = [row("q", "proceed")]
    r.engine._bind_stored_rows(live, live, 1)
    assert r.ids() == [None] * 3


def test_a_repeat_older_than_the_rows_nearest_the_end_still_counts(rig):
    """65 newer rows lie between the first "ok" and the end, more than the 64 the binding read before."""
    between = [row(None, f"old {i}", "assistant" if i % 2 else "user") for i in range(64)]
    r = rig().start().send([row(None, "ok"), *between, row(None, "ok"), row("k", "known", "assistant")]).start()
    live = [row("u", "ok"), row("k", "known", "assistant")]
    r.engine._bind_stored_rows(live, live, 2)
    assert "u" not in r.ids()


def test_a_prompt_stored_with_a_stamp_is_bound_when_it_is_the_only_one(rig):
    r = rig().start("content").send(without_ids([row(None, "first"), row(None, "yes", "assistant"), row(None, STAMPED)]))
    live = [row("q", "proceed")]
    r.start().engine._bind_stored_rows(live, live, 1)
    assert r.ids() == [None, None, "q"]


def test_a_resume_whose_rows_are_all_known_stores_nothing(rig):
    """The last stored row has no id and the host does not send it. No live row is unknown, so none can be it."""
    r = rig().start().send([row("keep", "keep"), row(None, "store-only", "assistant")])
    for _ in range(2):
        r.start().send([row("keep", "keep")])
    assert r.ids() == ["keep", None]


def test_a_binding_that_failed_is_tried_again(rig, monkeypatch):
    live = turns(6)
    r = rig().start("content").send(without_ids(live)).start()

    def fail(*_, **__):
        raise sqlite3.OperationalError("database is locked")

    with monkeypatch.context() as patched:
        patched.setattr(reconcile.host_uid, "bind", fail)
        r.send(live)
    assert r.ids() == [None] * 6
    r.start().send(live)  # the same process: a gateway builds a new engine on many turns
    assert r.ids() == [m[MESSAGE_UID] for m in live]


def test_an_id_left_unproven_is_not_searched_again_after_a_restart(rig, monkeypatch):
    ok = row("ok", "ok", "assistant")
    r = rig().start("content").send(without_ids(worked(ok, ok))).start("content").send(worked(ok))
    unproven = ("SELECT value FROM metadata WHERE key LIKE 'host_uid_unproven:%'",)
    assert r.ids() == ["q", "a1", "t1", None, None, "a2", "t2"] and r.query(*unproven) == [('["ok"]',)]
    searched, real = [], LCMEngine._stored_rows_after_frontier
    monkeypatch.setattr(LCMEngine, "_stored_rows_after_frontier", lambda self: searched.append(1) or real(self))
    monkeypatch.setattr(reconcile.host_uid, "_reported", set())  # a new process remembers nothing
    r.start("content").engine._bind_stored_rows(worked(ok), worked(ok), 6)
    assert searched == []
    r.stop()
    with sqlite3.connect(r.home / "lcm.db") as conn:
        conn.executescript(reconcile.host_uid.bind.__doc__.split("undone:")[1])
    assert r.ids() == [None] * 7 and r.query(*unproven) == []
    r.start("content").engine._bind_stored_rows(worked(ok), worked(ok), 6)
    assert searched == [1] and r.ids() == ["q", "a1", "t1", None, None, "a2", "t2"]


@pytest.mark.parametrize("mode", MODES)
def test_a_session_with_more_rows_than_the_cap_is_not_bound(rig, monkeypatch, mode):
    live = turns(6)
    r = rig().start("content").send(without_ids(live))
    monkeypatch.setattr(reconcile.host_uid, "_BIND_ROWS", 5)
    r.start(mode).send([*live, row("n1", "new")])
    assert r.ids() == [None] * 6 + ["n1"]  # text still knows the old rows
    monkeypatch.setattr(reconcile.host_uid, "_BIND_ROWS", 7)
    r.start(mode).send([*live, row("n1", "new")])
    assert r.ids() == [m[MESSAGE_UID] for m in live] + ["n1"]


@pytest.mark.parametrize("text", [
    lambda i: f"[IMPORTANT: The user has invoked the skill.]\n\nits long text\n\nwords {i}",  # a typed /skill command
    lambda i: f"[Wed 2026-11-11 23:{i // 60:02d}:{i % 60:02d} PST] proceed",
], ids=["same opening", "same words sent at other times"])
def test_many_messages_alike_at_first_are_not_compared_each_with_each(rig, monkeypatch, text):
    old = [m for i in range(200) for m in (row(f"u{i}", text(i)), row(f"a{i}", f"answer {i}", "assistant"))]
    r = rig().start("content").send(without_ids(old)).start()
    compared, real = [], LCMEngine._user_row_rerenders_stored
    monkeypatch.setattr(LCMEngine, "_user_row_rerenders_stored",
                        staticmethod(lambda *texts: compared.append(1) or real(*texts)))
    r.engine._bind_stored_rows(old, old, len(old))
    assert r.ids() == [m[MESSAGE_UID] for m in old]
    assert len(compared) <= len(old)  # each with each: 40,000


NOTE = "[Triggering message id: `1` — use as `message_id` for reply/react/pin via the discord tools.]\n\n"
PIECES = st.lists(st.sampled_from(["a", "b", " ", "\n", "\n\n", "\n\n", STAMPED.removesuffix("proceed"), NOTE,
                                   "[System note: x]\n\n"]), max_size=8)


@given(PIECES, st.data())
def test_two_user_rows_that_may_be_one_have_the_same_lookup_key(pieces, data):
    added = [data.draw(st.sampled_from(["", "", STAMPED.removesuffix("proceed"),
                                        STAMPED.removesuffix("proceed") + NOTE])) for _ in pieces]
    host, stored = "".join(pieces), "".join(extra + piece for extra, piece in zip(added, pieces))
    if LCMEngine._user_row_rerenders_stored(host, stored):
        assert LCMEngine._user_row_lookup_key(host) == LCMEngine._user_row_lookup_key(stored)


def test_a_binding_does_not_hold_the_first_message_while_another_process_writes(rig):
    """Nothing is to be stored, so only the binding needs the write lock."""
    live = turns(6)
    r = rig().start("content").send(without_ids(live)).start()
    own_wait = r.engine._store.connection.execute("PRAGMA busy_timeout").fetchone()
    other = sqlite3.connect(r.home / "lcm.db", isolation_level=None)
    try:
        other.execute("BEGIN IMMEDIATE")
        began = time.monotonic()
        r.send(live)
        assert time.monotonic() - began < own_wait[0] / 1000 / 3
    finally:
        other.close()
    assert r.ids() == [None] * 6
    assert r.engine._store.connection.execute("PRAGMA busy_timeout").fetchone() == own_wait
    r.start().send(live)
    assert r.ids() == [m[MESSAGE_UID] for m in live]


def hide(r, store_id, by):
    with sqlite3.connect(r.home / "lcm.db") as conn:
        conn.execute("UPDATE messages SET superseded_by = ? WHERE store_id = ?", (str(by), store_id))


def test_a_hidden_row_does_not_hide_an_unbound_one(rig):
    """The hidden row has an id and must not make up for the visible row without one."""
    known = worked()
    r = rig().start().send([row(None, "gone"), *known, row(None, "c", "assistant"), row("h", "hidden")])
    hide(r, 8, 7)
    unbound = reconcile.host_uid.has_unbound_rows
    assert unbound(r.engine._store, SID, after=6) and not unbound(r.engine._store, SID, after=7)
    r.start().send([*known, row("u7", "c", "assistant")])
    assert r.ids() == [None, *(m[MESSAGE_UID] for m in known), "u7", "h"]


# -- The engine's own rows ----------------------------------------------------------------------------------

LONG = " blah" * 160
COMPACT = {"leaf_chunk_tokens": 800, "fresh_tail_count": 4, "fresh_tail_token_budget_enabled": False}


@pytest.fixture
def summaries(monkeypatch):
    monkeypatch.setattr(lcm_engine, "summarize_with_escalation", lambda *a, **k: ("summary of older turns", 1))


def compacted(r, live, mode="uid"):
    r.start(mode, **COMPACT).send(live)
    return r.engine.compress([dict(m) for m in live], current_tokens=180_000, force=True)


def test_a_summary_is_listed_and_never_stored(rig, summaries, monkeypatch):
    live = turns(20, LONG)
    r = rig()
    out = compacted(r, live)
    summary = out[0]
    nodes = [n for n, in r.query("SELECT node_id FROM summary_nodes ORDER BY node_id")]
    (uid, session_id, kind, node_ids), = r.query("SELECT host_uid, session_id, kind, node_ids FROM emitted_rows")
    assert (uid, session_id, kind) == (summary[MESSAGE_UID], SID, "summary") and sorted(json.loads(node_ids)) == nodes
    # Without its wording, the id alone must do.
    reworded = [{**summary, "content": "reworded"}, *out[1:]]
    no_text(monkeypatch)
    r.send([*reworded, row("n1", "new")])
    r.start(**COMPACT).send([*reworded, row("n1", "new"), row("n2", "later", "assistant")])
    assert r.ids() == [m[MESSAGE_UID] for m in live] + ["n1", "n2"]
    assert r.engine._is_replayed_context_scaffold_message(reworded[0])


def test_a_summary_with_a_new_message_merged_in_is_stored(rig, summaries):
    r = rig()
    out = compacted(r, turns(20, LONG))
    merged = dict(out[0])
    record_absorbed_message(merged, row("n1", "please keep this"))
    merged["content"] += "\n\nplease keep this"
    for _ in range(2):
        r.start(**COMPACT).send([merged, *out[1:]])
    assert len(r.query("SELECT 1 FROM messages WHERE content LIKE '%please keep this%'")) == 1


def test_a_message_merged_into_a_note_is_stored_when_text_decides(rig):
    """The session has a row without an id, so the resume goes by text. The note's id must not hide the new words."""
    r = rig().start().send([row(None, "old"), row("a", "answer", "assistant")])
    reconcile.host_uid.record_emitted(r.engine._store, SID, "e", "note")
    note = row("e", "<relevant-memories>note</relevant-memories>\n\nkeep this")
    record_absorbed_message(note, row("new", "keep this"))
    for _ in range(2):
        r.start().send([note])
    assert len(r.query("SELECT 1 FROM messages WHERE content LIKE '%keep this%'")) == 1


def test_a_stub_for_a_missing_tool_result_is_a_note(rig, summaries):
    call = [{"id": "c1", "type": "function", "function": {"name": "t", "arguments": "{}"}}]
    live = [*turns(18, LONG), row("a1", "", "assistant", tool_calls=call), row("q", "and now?")]
    r = rig()
    out = compacted(r, live)
    stub, = [m for m in out if m["role"] == "tool"]
    assert (stub[MESSAGE_UID], "note") in r.query("SELECT host_uid, kind FROM emitted_rows")
    r.send([*out, row("n1", "new", "assistant")]).start(**COMPACT).send([*out, row("n1", "new", "assistant")])
    assert r.ids() == [m[MESSAGE_UID] for m in live] + ["n1"]


def test_a_kept_objective_without_a_summary_is_an_objective(rig):
    r = rig().start(**COMPACT)
    r.engine._pending_context_anchor_messages = [row("u1", "the request")]
    out = r.engine._assemble_context(None, [row("a1", "working", "assistant")])
    assert r.query("SELECT host_uid, kind, node_ids FROM emitted_rows") == [(out[0][MESSAGE_UID], "objective", None)]


@pytest.mark.parametrize("mode", ["content", "shadow"])
def test_the_other_modes_hand_out_no_ids(rig, summaries, mode):
    out = compacted(rig(), turns(20, LONG), mode)
    assert MESSAGE_UID not in out[0]


def test_a_failed_record_does_not_stop_a_compaction(rig, summaries, monkeypatch):
    def fail(*_, **__):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(reconcile.host_uid, "record_emitted", fail)
    r = rig()
    out = compacted(r, turns(20, LONG))
    assert out[0]["_lcm_summary"] and not r.engine._store.connection.in_transaction
    r.send([*out, row("n1", "new")])  # the wording still tells
    assert r.ids()[-1] == "n1" and len(r.ids()) == 21


# -- The map from a live row to its stored one --------------------------------------------------------------

def test_the_row_map_goes_by_id(rig, monkeypatch):
    live = turns(6)
    r = rig().start().send(live)
    changed = [{**live[0], "content": "[shortened]"}, *live[1:], row("n1", "not stored yet")]
    no_text(monkeypatch)
    ids = r.engine._get_store_id_map_for_messages(changed)
    assert [ids.get(id(m)) for m in changed] == [i for i, in r.query("SELECT store_id FROM messages")] + [None]


def test_a_row_without_an_id_is_still_mapped_by_text(rig):
    r = rig().start().send([row("u1", "one"), row(None, "two", "assistant"), row("u3", "one")])
    live = [row(None, "two", "assistant"), row("u3", "one")]
    ids = r.engine._get_store_id_map_for_messages(live)
    assert [ids.get(id(m)) for m in live] == [2, 3]


def mapped(r, live):
    ids = r.engine._get_store_id_map_for_messages(live)
    return [ids.get(id(m)) for m in live]


def test_a_new_row_next_to_a_row_without_an_id_is_not_mapped_by_text(rig):
    r = rig().start().send([row("old", "ok")])
    assert mapped(r, [row("new", "ok"), row(None, "unrelated", "assistant")]) == [None, None]


def test_an_unknown_id_is_not_mapped_to_the_row_of_another_id(rig):
    """The session has a row without an id, so an unknown one is compared by text, but never with a bound row."""
    r = rig().start().send([row(None, "first"), row("old", "ok", "assistant")])
    assert mapped(r, [row("u1", "first"), row("new", "ok", "assistant")]) == [1, None]


def test_the_row_map_skips_a_hidden_row(rig):
    r = rig().start().send([row("u1", "one"), row("u2", "copy", "assistant"), row(None, "copy", "assistant")])
    hide(r, 2, 3)
    assert mapped(r, [row("u1", "one"), row("u2", "copy", "assistant")]) == [1, 3]


def test_the_row_map_takes_the_stored_copy_with_the_same_merged_rows(rig):
    one, merged = row("u1", "one"), row("u1", "one")
    record_absorbed_message(merged, row("u2", "two"))
    merged["content"] += "\n\ntwo"
    r = rig().start().send([one]).start().send([merged])
    assert r.ids() == ["u1", "u1"]
    assert mapped(r, [merged]) == [2] and mapped(r, [one]) == [1]


def test_a_row_stored_only_with_others_merged_in_is_not_mapped_by_its_id(rig):
    r = rig().start().send([merged_row()])
    assert mapped(r, [row("a", "one")]) == [None] and mapped(r, [merged_row()]) == [1]


def test_text_skips_a_stored_row_that_is_another_message(rig):
    """The first "ok" is the row of a message the host has shortened since. The second one is still free."""
    r = rig().start().send([row("known", "ok"), row(None, "ok")])
    assert mapped(r, [row("known", "[shortened]"), row("legacy", "ok")]) == [1, 2]


def test_text_looks_only_between_the_rows_known_by_id(rig):
    r = rig().start().send([row(None, "ok"), row("k", "known", "assistant"), row(None, "ok"), row("e", "end", "assistant"),
                            row(None, "ok")])
    assert mapped(r, [row("k", "[shortened]", "assistant"), row("u", "ok"), row("e", "end", "assistant")]) == [2, 3, 4]


@pytest.mark.parametrize("stored, live, want", [("xax", "ax", [2, 3]), ("yxxy", "xy", [2, 4]), ("xyxy", "xy", [1, 2]),
                                                ("xaxb", "axb", [2, 3, 4]), ("xa", "ax", [2, 1])])
def test_of_two_copies_of_an_id_the_one_in_order_is_mapped(rig, stored, live, want):
    r = rig().start()
    for name in stored:  # past the ingest, which would not store an id twice
        r.engine._store.append(SID, row(name, name))
    assert r.ids() == [*stored]
    assert mapped(r, [row(name, name) for name in live]) == want


def test_a_new_row_does_not_take_the_place_of_an_older_one_with_its_text(rig):
    """The last "ok" is new: the only stored one after "end" is another message's. The first has a stored row."""
    r = rig().start().send([row("k", "start"), row(None, "ok"), row("e", "end", "assistant"), row("foreign", "ok")])
    live = [row("k", "start"), row("legacy", "ok"), row("e", "end", "assistant"), row("new", "ok")]
    assert mapped(r, live) == [1, 2, 3, None]


def test_an_id_merged_into_a_row_is_not_the_id_of_that_row(rig):
    def both(own, other):
        merged = row(own, f"{own}\n\n{other}")
        record_absorbed_message(merged, row(other, other))
        return merged
    r = rig().start().send([both("a", "b")])
    assert mapped(r, [both("b", "a")]) == [None] and mapped(r, [both("a", "b")]) == [1]


def test_a_merged_row_stored_only_in_parts_is_not_mapped_to_one_of_them(rig):
    merged = row("u1", "one")
    record_absorbed_message(merged, row("u2", "two"))
    merged["content"] += "\n\ntwo"
    r = rig().start().send([row("u1", "one"), row("u2", "two")])
    assert mapped(r, [merged]) == [None]


def test_shadow_maps_by_text_and_logs_a_difference_once(rig, caplog):
    r = rig().start("shadow").send([row("u1", "yes"), row("a1", "private words", "assistant"), row("u2", "yes")])
    live = [row("u2", "yes")]  # text takes the first "yes"
    with caplog.at_level(logging.INFO):
        for _ in range(2):
            assert r.engine._get_store_id_map_for_messages(live) == {id(live[0]): 1}
    lines = [m for m in caplog.messages if "name=lcm_store_id_map" in m]
    assert len(lines) == 1 and "key=u2 " in lines[0] and "today=1 by_id=3" in lines[0]


@pytest.mark.parametrize("mode", ["shadow", "uid"])
def test_a_failed_lookup_maps_by_text(rig, monkeypatch, mode):
    live = turns(4)
    r = rig().start(mode).send(live)

    def fail(*_, **__):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(reconcile.host_uid, "stored_ids", fail)
    assert list(r.engine._get_store_id_map_for_messages(live).values()) == [1, 2, 3, 4]


def test_the_change_is_listed_as_fork_surface():
    listed = (Path(reconcile.__file__).parent / "VENDORED_FROM.txt").read_text(encoding="utf-8")
    for name in ("host_uid_bound:", "_bind_stored_rows", "_emit_row", Path(__file__).name):
        assert name in listed
