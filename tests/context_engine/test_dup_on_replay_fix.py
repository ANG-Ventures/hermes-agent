"""Dup-on-replay: a restart after a compaction must not store the kept tail again.

After a compaction the replayed active context is [scaffold/summary head] + [fresh tail of already-stored rows]. The
head breaks a prefix-based replay proof, so the already-stored tail was appended again (the 349->5962 store_id pattern
observed live). In mode ``uid`` the host's message ids decide: a row with a stored id is not stored again, and a new
message that repeats an old text has an id of its own and is never dropped.
"""
import sqlite3

import pytest

from plugins.context_engine.lcm.engine import LCMEngine
from plugins.context_engine.lcm.config import LCMConfig

SCAFFOLD = (
    "[Note: This conversation uses Lossless Context Management (LCM). "
    "Earlier turns have been compacted into hierarchical summaries below.]"
)
SUMMARY = "[Recent Summary (d0, node 1)] foo [Expand for details: bar]"


def _engine(tmp_path):
    eng = LCMEngine(config=LCMConfig(replay_identity="uid"))
    eng._bind_storage(str(tmp_path / "lcm.db"))
    eng._session_id = "S"
    return eng, str(tmp_path / "lcm.db")


def _base(n=400):
    return [
        {"role": "user" if i % 2 == 0 else "assistant", "content": f"m{i}", "message_uid": f"u{i}"}
        for i in range(n)
    ]


def _new(uid, *rows):
    """New messages with the text of ``rows``."""
    return [{**m, "message_uid": f"{uid}{i}"} for i, m in enumerate(rows)]


def _count(db, content):
    return sqlite3.connect(db).execute(
        "SELECT COUNT(*) FROM messages WHERE content=?", (content,)
    ).fetchone()[0]


class TestDupOnReplayFix:
    def test_compacted_replay_does_not_duplicate_stored_tail(self, tmp_path):
        eng, db = _engine(tmp_path)
        base = _base()
        eng._store.append_batch("S", base)
        n0 = eng._store.get_session_count("S")
        comp = (
            [{"role": "system", "content": SCAFFOLD},
             {"role": "assistant", "content": SUMMARY}]
            + [dict(m) for m in base[-40:]]
        )
        eng._ingest_cursor_needs_reconcile = True
        eng._ingest_messages(comp)
        assert eng._store.get_session_count("S") == n0  # nothing re-ingested
        assert all(_count(db, m["content"]) == 1 for m in base[-40:])

    def test_compacted_replay_with_genuine_new_tail_ingests_only_new(self, tmp_path):
        eng, db = _engine(tmp_path)
        base = _base()
        eng._store.append_batch("S", base)
        n0 = eng._store.get_session_count("S")
        comp = (
            [{"role": "system", "content": SCAFFOLD},
             {"role": "assistant", "content": SUMMARY}]
            + [dict(m) for m in base[-40:]]
            + [{"role": "user", "content": "GENUINELY_NEW_TURN", "message_uid": "new"}]
        )
        eng._ingest_cursor_needs_reconcile = True
        eng._ingest_messages(comp)
        assert eng._store.get_session_count("S") == n0 + 1
        assert _count(db, "GENUINELY_NEW_TURN") == 1
        assert all(_count(db, m["content"]) == 1 for m in base[-40:])

    def test_tail_only_no_scaffold_still_ingests_dup_over_loss(self, tmp_path):
        """SACRED no-loss: an anchorless delta of new messages is ingested, even
        if it repeats the text of the durable tail."""
        eng, db = _engine(tmp_path)
        base = _base()
        eng._store.append_batch("S", base)
        n0 = eng._store.get_session_count("S")
        eng._ingest_cursor_needs_reconcile = True
        eng._ingest_messages(_new("n", *base[-10:]))  # no scaffold head
        assert eng._store.get_session_count("S") == n0 + 10  # ingested, not dropped

    def test_full_identical_replay_is_clean(self, tmp_path):
        eng, db = _engine(tmp_path)
        base = _base()
        eng._store.append_batch("S", base)
        n0 = eng._store.get_session_count("S")
        eng._ingest_cursor_needs_reconcile = True
        eng._ingest_messages([dict(m) for m in base])
        assert eng._store.get_session_count("S") == n0

    def test_scaffold_with_genuinely_new_content_ingests(self, tmp_path):
        """Scaffold head but the tail does NOT match the store -> must ingest."""
        eng, db = _engine(tmp_path)
        base = _base()
        eng._store.append_batch("S", base)
        n0 = eng._store.get_session_count("S")
        comp = [
            {"role": "system", "content": SCAFFOLD},
            {"role": "user", "content": "totally new A", "message_uid": "a"},
            {"role": "assistant", "content": "new B", "message_uid": "b"},
        ]
        eng._ingest_cursor_needs_reconcile = True
        eng._ingest_messages(comp)
        assert eng._store.get_session_count("S") == n0 + 2

    @pytest.mark.parametrize("n", [40, 600, 9400])
    def test_no_dup_across_session_sizes(self, tmp_path, n):
        eng, db = _engine(tmp_path)
        base = _base(n)
        eng._store.append_batch("S", base)
        n0 = eng._store.get_session_count("S")
        tail = min(40, n)
        comp = (
            [{"role": "system", "content": SCAFFOLD},
             {"role": "assistant", "content": SUMMARY}]
            + [dict(m) for m in base[-tail:]]
        )
        eng._ingest_cursor_needs_reconcile = True
        eng._ingest_messages(comp)
        assert eng._store.get_session_count("S") == n0

    def test_repeating_tail_pattern_preserves_genuine_new_turns(self, tmp_path):
        """Greptile #107 P1 (dup-over-loss): when the durable store ends with a
        REPEATING identity pattern and the post-compaction replay is the kept
        fresh tail [A,B,A,B] followed by GENUINELY-NEW [A,B], the new turns must
        be stored, and the kept tail must not."""
        eng, db = _engine(tmp_path)
        A = {"role": "user", "content": "AAA"}
        B = {"role": "assistant", "content": "BBB"}
        base = _base(20)
        pattern = _new("p", A, B, A, B, A, B)
        stored = base + pattern
        eng._store.append_batch("S", stored)
        n0 = eng._store.get_session_count("S")
        replay = (
            [{"role": "system", "content": SCAFFOLD},
             {"role": "assistant", "content": SUMMARY}]
            + [dict(m) for m in pattern[-4:]]
            + _new("n", A, B)
        )
        eng._ingest_cursor_needs_reconcile = True
        eng._ingest_messages(replay)
        # SACRED no-loss: the 2 genuinely-new turns must be ingested.
        assert eng._store.get_session_count("S") == n0 + 2

    def test_preserved_objective_outside_compaction_head_does_not_skip(self, tmp_path):
        """Greptile #107 P1 (2nd): a genuinely-new replay (NO real compaction
        scaffold) whose turns include a message starting with the weak
        '[Current user objective preserved from compacted history]' prefix —
        which _is_replayed_context_scaffold_message also matches — must be
        stored, even when the trailing turns coincidentally match the stored
        tail."""
        eng, db = _engine(tmp_path)
        A = {"role": "user", "content": "AAA"}
        B = {"role": "assistant", "content": "BBB"}
        PREFIX = "[Current user objective preserved from compacted history]"
        eng._store.append_batch("S", _base(20) + _new("old", A, B))
        # replay: genuinely-new turns; one trips the WEAK scaffold prefix, then
        # [A,B] that coincidentally match the stored tail — must be ingested.
        replay = [{"role": "user", "content": PREFIX + " do next", "message_uid": "x"}, *_new("n", A, B)]
        eng._ingest_cursor_needs_reconcile = True
        eng._ingest_messages(replay)
        # the genuinely-new A and B must each now appear twice (stored + new).
        con = sqlite3.connect(db)
        assert con.execute("SELECT COUNT(*) FROM messages WHERE content='AAA'").fetchone()[0] == 2
        assert con.execute("SELECT COUNT(*) FROM messages WHERE content='BBB'").fetchone()[0] == 2

    @pytest.mark.parametrize("head, stored", [
        ({"role": "system", "content": SCAFFOLD}, False),
        ({"role": "assistant", "content": SUMMARY}, False),
        ({"role": "user", "content": "[Current user objective preserved from compacted history] x"}, False),
        ({"role": "user", "content": "an ordinary turn"}, True),
    ])
    def test_only_the_engines_own_rows_are_left_out(self, tmp_path, head, stored):
        """The LCM system note, a summary and a kept objective are not messages, also when the host gave them an id. What
        stands behind them is decided by its own id: the stored row stays single and the new one is stored."""
        eng, db = _engine(tmp_path)
        base = _base(4)
        eng._store.append_batch("S", base)
        eng._ingest_cursor_needs_reconcile = True
        eng._ingest_messages([{**head, "message_uid": "head"}, *base[-2:], *_new("n", base[-1])])
        assert _count(db, head["content"]) == stored
        assert _count(db, base[-2]["content"]) == 1
        assert _count(db, base[-1]["content"]) == 2

    def test_reconciled_durable_tail_does_not_double_count_new_repeat(self, tmp_path):
        """Greptile #107 P1 (3rd): a genuinely-new row that repeats the text of
        the last stored row, right behind it, must be stored.

        Scenario: store ends with a 'go'. On restart the active context is
        [LCM system note] + [full fresh tail incl. 'go' (already stored)] +
        [a genuinely-new 'go']. The new 'go' must survive (count 'go' == 2:
        1 stored + 1 new)."""
        eng, db = _engine(tmp_path)
        go = {"role": "user", "content": "go"}
        stored = _base(8) + _new("old", go)
        eng._store.append_batch("S", stored)
        n0 = eng._store.get_session_count("S")
        replay = (
            [{"role": "system", "content": SCAFFOLD}]
            + _base(8)
            + _new("old", go)   # already-stored fresh tail
            + _new("n", go)     # genuinely NEW, same text
        )
        eng._ingest_cursor_needs_reconcile = True
        eng._ingest_messages(replay)
        assert eng._store.get_session_count("S") == n0 + 1
        assert _count(db, "go") == 2

    def test_scaffold_only_cursor_advance_still_dedups_stored_tail(self, tmp_path):
        """Counterpart: a scaffold head and then only already-stored rows."""
        eng, db = _engine(tmp_path)
        stored = _base(10)
        eng._store.append_batch("S", stored)
        n0 = eng._store.get_session_count("S")
        replay = (
            [{"role": "system", "content": SCAFFOLD},
             {"role": "assistant", "content": SUMMARY}]
            + _base(10)  # already-stored fresh tail, no genuinely-new rows
        )
        eng._ingest_cursor_needs_reconcile = True
        eng._ingest_messages(replay)
        assert eng._store.get_session_count("S") == n0
