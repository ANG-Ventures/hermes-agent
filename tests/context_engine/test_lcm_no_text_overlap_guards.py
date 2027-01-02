"""The guards that repaired the mistakes of matching by text are gone: in mode ``uid`` the host's message ids alone keep a
resume from storing a row twice or losing one (t_bf64e515; ontology A1, slice U4).

Each test drives the real engine, with a restart where a gateway has one.
"""
import json
import sqlite3
from pathlib import Path

import pytest

from plugins.context_engine.lcm import engine as lcm_engine, host_uid
from plugins.context_engine.lcm.bind_stored import _OfflineEngine
from plugins.context_engine.lcm.config import LCMConfig
from plugins.context_engine.lcm.engine import LCMEngine
from session_rules.turns import MESSAGE_UID, record_absorbed_message

SID = "s"
LONG = " blah" * 160
COMPACT = {"leaf_chunk_tokens": 800, "fresh_tail_count": 4, "fresh_tail_token_budget_enabled": False}
GONE = ("_compacted_replay_stored_tail_overlap", "_compacted_replay_candidates", "_rebind_replay_stored_window_overlap",
        "_is_strong_compaction_scaffold", "_is_summary_node_replay_message", "_is_context_summary_content",
        "_is_suspicious_stale_no_overlap_snapshot", "_skip_stored_replay_tail", "_cached_stored_row_identities",
        "_compute_store_id_map_for_messages")


def row(uid, content, role="user"):
    return {"role": role, "content": content, **({MESSAGE_UID: uid} if uid else {})}


def turns(n, words="", name="u"):
    return [row(f"{name}{i}", f"{name} text {i}{words}", "assistant" if i % 2 else "user") for i in range(n)]


def merged(own, other, text="one", more="two"):
    """What the host makes of two user rows in a row."""
    both = row(own, text)
    record_absorbed_message(both, row(other, more))
    both["content"] += f"\n\n{more}"
    return both


def called(n):
    call = [{"id": f"c{n}", "type": "function", "function": {"name": "t", "arguments": "{}"}}]
    return [{**row(f"a{n}", "", "assistant"), "tool_calls": call},
            {**row(f"t{n}", f"result {n}", "tool"), "tool_call_id": f"c{n}"}]


def no_ids(rows):
    return [{k: v for k, v in m.items() if k not in (MESSAGE_UID, "_absorbed_message_uids")} for m in rows]


class Rig:
    """One lcm.db and the engine bound to it."""

    def __init__(self, home: Path):
        self.home, self.engine = home, None

    def config(self, **kwargs):
        return LCMConfig(database_path=str(self.home / "lcm.db"), **{"replay_identity": "uid", **kwargs})

    def start(self, **kwargs):
        """A new process: a fresh engine on the same file."""
        self.stop()
        self.engine = LCMEngine(config=self.config(**kwargs), hermes_home=str(self.home))
        self.engine.update_model(model="m", context_length=200_000)
        self.engine.on_session_start(SID, platform="cli", context_length=200_000)
        return self

    def send(self, messages):
        return self.engine._ingest_messages([dict(m) for m in messages])

    def compress(self, messages):
        return self.engine.compress([dict(m) for m in messages], current_tokens=180_000, force=True)

    def bind_offline(self, messages):
        self.stop()
        engine = _OfflineEngine(self.config(), str(self.home), writable=True)
        try:
            engine.start(SID, "cli")
            return engine.bind([dict(m) for m in messages], "", apply=True)
        finally:
            engine.shutdown()

    def stop(self):
        if self.engine is not None:
            self.engine.shutdown()
            self.engine = None

    def query(self, sql, *args):
        with sqlite3.connect(self.home / "lcm.db") as conn:
            return conn.execute(sql, args).fetchall()

    def ids(self):
        return [uid for uid, in self.query("SELECT host_uid FROM messages ORDER BY store_id")]


@pytest.fixture
def rig(tmp_path, monkeypatch):
    monkeypatch.setattr(lcm_engine, "summarize_with_escalation", lambda *a, **k: ("summary of older turns", 1))
    made = Rig(tmp_path)
    yield made
    made.stop()


def uids(rows):
    return [m[MESSAGE_UID] for m in rows]


@pytest.mark.parametrize("name", GONE)
def test_the_guard_is_gone(name):
    assert not hasattr(LCMEngine, name)


@pytest.mark.parametrize("store_only", [False, True], ids=["as stored", "a store-only row at the end"])
def test_a_compacted_list_sent_by_three_new_processes_is_stored_once(rig, store_only):
    live = turns(20, LONG)
    rig.start(**COMPACT).send(live)
    out = rig.compress(live)
    assert len(out) < len(live)
    if store_only:
        rig.engine._store.append(SID, row(None, "a row the host never sends", "tool"))
    stored, sent = rig.ids(), out
    for n in range(3):
        sent = [*sent, *turns(2, name=f"n{n}")]
        rig.start(**COMPACT).send(sent)
        stored += uids(sent[-2:])
        assert rig.ids() == stored, f"restart {n + 1}"


def test_text_deciding_a_resume_does_not_store_a_row_with_a_known_id_again(rig):
    """The stored row without an id is newer than every known one, so the new messages could be it and the text is
    compared. The summary at the top ends that match at once, but the ids of the kept rows are stored."""
    live = turns(20, LONG)
    rig.start(**COMPACT).send(live)
    out = rig.compress(live)
    rig.engine._store.append(SID, row(None, "no id", "assistant"))
    rig.start(**COMPACT).send([*out, row("n1", "new"), row("n2", "newer", "assistant")])
    assert rig.ids() == [*uids(live), None, "n1", "n2"]


def test_a_failed_lookup_stores_the_rows_text_calls_new(rig, monkeypatch):
    rig.start().send([row(None, "old"), *turns(2)])
    rig.start()

    def fail(*_, **__):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(host_uid, "known", fail)
    rig.send([row(None, "old"), *turns(2), row("n1", "new")])
    assert rig.ids() == [None, "u0", "u1", "n1"]


# -- t_ab0c042c, items 2 to 5 -------------------------------------------------------------------------------

@pytest.mark.parametrize("bound", [False, True], ids=["text decides", "bound offline"])
def test_a_message_stored_alone_and_in_an_older_merged_copy_without_an_id_is_not_stored_again(rig, bound):
    """Item 2. The own id of the merged copy is on another row, which has no other message merged in."""
    live = [merged("a", "b"), *called(1), *called(2)]
    rig.start().send(no_ids(live))
    rig.engine._store.append(SID, row("a", "one"))
    if bound:
        assert rig.bind_offline(live).bound == 5
        assert rig.query("SELECT host_uid, host_absorbed_uids FROM messages WHERE host_uid = 'a'") == [
            ("a", '["b"]'), ("a", None)]
    for _ in range(2):
        rig.start().send(live)
    assert len(rig.ids()) == 6


def test_a_merged_row_far_back_is_known_by_its_own_id(rig, monkeypatch):
    """Item 3. Only the newest rows are searched for a merged id, and the row that has both lies before them."""
    monkeypatch.setattr(host_uid, "_MERGE_WINDOW", 3)
    live = [merged("a", "b"), *turns(8)]
    rig.start().send(live)
    for _ in range(2):
        rig.start().send(live)
    assert rig.ids() == uids(live)
    rig.start().send([merged("a", "c"), *live[1:]])  # its own id is known, the message merged in since is not
    assert rig.ids() == [*uids(live), "a"]


def test_a_second_stored_copy_is_not_sent_to_the_model(rig):
    """Item 4. What the model reads is the live list and the summaries. No stored row is ever added to it."""
    live = turns(20, LONG)
    rig.start(**COMPACT).send(no_ids(live))
    rig.query("UPDATE messages SET content = content || ' (the old copy)'")
    returned = rig.send(live)
    out = rig.compress(live)
    assert len(rig.query("SELECT 1 FROM messages")) >= 20
    for context in (returned, out):
        texts = [str(m["content"]) for m in context]
        assert not any("the old copy" in text for text in texts)
        assert texts.count(live[-1]["content"]) == 1


def test_a_row_stored_with_merged_ids_and_no_own_id_gets_it_offline(rig):
    """Item 5. The host can merge a message into a row that has no id yet, and give it one when it saves it."""
    early = {"role": "user", "content": "one"}
    record_absorbed_message(early, row("b", "two"))
    early["content"] += "\n\ntwo"
    rig.start().send([early, *turns(3)])
    stored = "SELECT host_uid, host_absorbed_uids FROM messages ORDER BY store_id LIMIT 1"
    assert rig.query(stored) == [(None, '["b"]')]
    live = [{**early, MESSAGE_UID: "a"}, *turns(3)]
    other = [merged("a", "c"), *turns(3)]
    assert rig.bind_offline(other).bound == 0 and rig.query(stored) == [(None, '["b"]')]
    assert rig.bind_offline(live).bound == 1 and rig.query(stored) == [("a", '["b"]')]
    rig.start().send([*live, row("n1", "new")])
    assert rig.ids() == ["a", "u0", "u1", "u2", "n1"]


# -- A session that still has rows without an id -------------------------------------------------------------

def test_a_row_without_an_id_is_summarized_but_not_named_as_a_source(rig):
    """What such a session loses: the summary has its text, but does not lead back to the stored row."""
    live = turns(20, LONG)
    rig.start(**COMPACT).send([*no_ids(live[:2]), *live[2:]])
    out = rig.compress([*no_ids(live[:2]), *live[2:]])
    sources = [i for raw, in rig.query("SELECT source_ids FROM summary_nodes WHERE source_type = 'messages'")
               for i in json.loads(raw)]
    assert len(out) < len(live) and len(rig.ids()) == 20
    assert sources and not {1, 2}.intersection(sources) and min(sources) == 3


def test_a_summary_without_a_named_source_does_not_move_the_frontier_back(rig):
    live = no_ids(turns(20, LONG))
    rig.start(**COMPACT).send(live)
    rig.engine._last_compacted_store_id = 2
    assert len(rig.compress(live)) < len(live)
    assert rig.engine._last_compacted_store_id == 2


def test_the_change_is_listed_as_fork_surface():
    listed = (Path(lcm_engine.__file__).parent / "VENDORED_FROM.txt").read_text(encoding="utf-8")
    for name in ("t_bf64e515", "known_rows", Path(__file__).name):
        assert name in listed
