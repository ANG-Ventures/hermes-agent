"""A session moved to another computer keeps its LCM summary tree (t_bd6e93fb).

Each computer is a home with its own ``lcm.db``. The live message list is what the state.db move carries.
"""
import copy
import json
import re
import sqlite3

import pytest

from plugins.context_engine.lcm import engine as lcm_engine
from plugins.context_engine.lcm.config import LCMConfig
from plugins.context_engine.lcm.dag import SummaryNode
from plugins.context_engine.lcm.session_move import (
    export_session_tree, import_session_tree, renumber_live_summaries)
from plugins.context_engine.lcm.tools import lcm_describe, lcm_expand

SID = "moved"


class Computer:
    def __init__(self, home):
        self.db, self.files = home / "lcm.db", home / "lcm-large-outputs"
        config = LCMConfig(database_path=str(self.db), fresh_tail_count=8, leaf_chunk_tokens=1500, condensation_fanin=3,
                           fresh_tail_token_budget_enabled=False, replay_identity="uid")
        self.engine = lcm_engine.LCMEngine(config=config, hermes_home=str(home))
        self.engine.update_model(model="m", context_length=200_000)

    def start(self, session_id=SID):
        self.engine.on_session_start(session_id, platform="cli", context_length=200_000)

    def talk(self, live, first, turns=14):
        for i in range(first, first + turns):
            live += [{"role": "user", "content": f"question {i}", "message_uid": f"q{i}"},
                     {"role": "assistant", "content": f"answer {i} " + "lorem ipsum " * 60, "message_uid": f"a{i}"}]
        live = self.engine.compress(live)
        assert self.engine._last_compression_status == "compacted"
        return [{k: v for k, v in row.items() if k != "_src_idx"} for row in live]

    def ids(self, table="summary_nodes", key="node_id", session_id=SID):
        with sqlite3.connect(self.db) as conn:
            return [r[0] for r in conn.execute(f"SELECT {key} FROM {table} WHERE session_id = ? ORDER BY {key}",
                                               (session_id,))]

    def answers(self):
        """describe and expand of every node, with each number written as its place in this store's order."""
        nodes = {n: i for i, n in enumerate(self.ids())}
        rows = {n: i for i, n in enumerate(self.ids("messages", "store_id"))}
        out = []
        for node_id in nodes:
            for tool in (lcm_describe, lcm_expand):
                answer = json.loads(tool({"node_id": node_id, "max_tokens": 10**9}, engine=self.engine))
                for item in [answer, *answer.get("expanded", ()), *answer.get("children", ())]:
                    if "node_id" in item:
                        item["node_id"] = nodes[item["node_id"]]
                    if "store_id" in item:
                        item["store_id"] = rows[item["store_id"]]
                out.append(answer)
        return out


def move(source, target):
    payload = json.loads(json.dumps(export_session_tree(source.db, source.files, SID)))
    return import_session_tree(target.db, target.files, payload)


@pytest.fixture
def pair(tmp_path, monkeypatch):
    """Two computers; the second already has a session of its own, so the two stores' numbers overlap."""
    def summarize(text, **_kwargs):
        said = text.split("question ", 1)[-1].split()[0]
        return f"SUMMARY from question {said}\nExpand for details about: question {said}", 1
    monkeypatch.setattr(lcm_engine, "summarize_with_escalation", summarize)
    a, b = Computer(tmp_path / "a"), Computer(tmp_path / "b")
    b.start("resident")
    b.talk([], 900)
    a.start()
    return a, b


def test_the_tree_answers_as_before_and_survives_the_next_compaction(pair):
    a, b = pair
    live = a.talk(a.talk(a.talk([], 1), 20), 40)
    assert len(a.ids()) == 4  # three leaves and the node over them
    before, resident = a.answers(), b.ids("messages", "store_id", "resident")
    [(old_top, new_top)] = move(a, b).items()
    b.start()
    assert b.answers() == before
    summarized = [c.ids("messages", "store_id").index(c.engine._last_compacted_store_id) for c in (a, b)]
    assert summarized[0] == summarized[1] > 0, "the mark of what is already summarized moved to another row"
    assert (old_top, new_top) == (a.ids()[-1], b.ids()[-1])
    assert not set(a.ids()) & set(b.ids()), "an old number names another node of the moved session"
    assert b.ids("messages", "store_id", "resident") == resident
    # Rows alone are not enough: without the tree this compaction drops the summary of questions 1 to 53.
    text = str(b.talk(copy.deepcopy(live), 60))
    assert f"node {new_top})" in text and "SUMMARY from question 1\\n" in text


def test_the_live_summary_headings_name_the_new_computers_numbers(pair):
    a, b = pair
    live = a.talk(a.talk([], 1), 20)
    named = lambda rows: sorted(set(map(int, re.findall(r" Summary \(d\d+, node (\d+)\)\]", str(rows)))))
    old = named(live)
    quoted = {"role": "user", "content": f"[Recent Summary (d0, node {old[0]})] was archived", "active": 0}
    numbers = move(a, b)
    b.start()
    assert old and any("error" in json.loads(lcm_expand({"node_id": node}, engine=b.engine)) for node in old)
    said = {"role": "user", "content": f"I saw [Recent Summary (d0, node {old[0]})] in the log. Please explain:\n"
                                       f"[Recent Summary (d0, node {old[0]})]\n[Expand for details: the tool]"}
    pasted = {"role": "user", "content": f"    [Recent Summary (d0, node {old[0]})]\n    [Expand for details: the tool]\n"}
    *moved, kept_said, kept_pasted, kept = renumber_live_summaries([*live, said, pasted, quoted], numbers)
    assert named(moved) == [numbers[node] for node in old] and (kept_said, kept_pasted, kept) == (said, pasted, quoted)
    assert [{**row, "content": None} for row in moved] == [{**row, "content": None} for row in live]
    for node in named(moved):
        assert "error" not in json.loads(lcm_expand({"node_id": node}, engine=b.engine))
    # What a pull of a copy that has no tree imports: the tree of the earlier stay goes.
    assert import_session_tree(b.db, b.files, {"session_id": SID, "messages": [], "nodes": [], "lifecycle": None,
                                               "files": {}}) == {} and b.ids() == []


def test_a_deep_tree_moves_there_and_back(pair):
    a, b = pair
    files = {"big.json": {"session_id": SID, "content": "the whole output"}}
    a.files.mkdir()
    (a.files / "big.json").write_text(json.dumps(files["big.json"]))
    marker = "[Externalized tool output: chars=16; ref=big.json]"
    rows = a.engine._store.append_batch(SID, [
        {"role": "user", "content": marker if i == 7 else f"row {i}"} for i in range(1200)])
    level, kind, depth = [rows[i:i + 4] for i in range(0, 1200, 4)], "messages", 0
    while len(level) > 1 or depth == 0:
        made = [a.engine._dag.add_node(SummaryNode(
            session_id=SID, depth=depth, summary=f"d{depth} n{i}", source_ids=ids, source_type=kind, created_at=i + 1.0))
            for i, ids in enumerate(level)]
        level, kind, depth = [made[i:i + 4] for i in range(0, len(made), 4)], "nodes", depth + 1
    before, count = a.answers(), len(a.ids())
    assert count > 384  # the largest tree in the fleet on 2026-12-25
    move(a, b)
    b.start()
    assert b.answers() == before
    assert json.loads((b.files / "big.json").read_text()) == files["big.json"]
    top = max(b.ids())
    move(b, a)
    assert a.answers() == before
    assert max(a.ids()) == top + count, "the numbers grow by the rows moved, not by the gaps between them"


def test_archived_sources_stay_counted_and_a_failed_import_changes_nothing(pair):
    a, b = pair
    a.talk([], 1)
    payload = export_session_tree(a.db, a.files, SID)
    import_session_tree(b.db, b.files, {**payload, "messages": []})  # what the retention job leaves of an old session
    b.start()
    described, expanded = b.answers()
    assert described["num_sources"] == a.answers()[0]["num_sources"] > 0 and expanded["expanded"] == []
    kept = b.ids()
    broken = {**payload, "nodes": [{**payload["nodes"][0], "summary": None}]}
    with pytest.raises(sqlite3.IntegrityError):
        import_session_tree(b.db, b.files, broken)
    assert b.ids() == kept

    def refused(numbers):
        raise RuntimeError("the rows that name these numbers were refused")
    for tree in (payload, {**payload, "messages": [], "nodes": []}):     # the caller's rows fail: the tree stays
        with pytest.raises(RuntimeError):
            import_session_tree(b.db, b.files, tree, then=refused)
        assert b.ids() == kept
    with pytest.raises(ValueError, match="not a payload file name"):
        import_session_tree(b.db, b.files, {**payload, "files": {"../x.json": {}}})
    assert export_session_tree(b.db, b.files, "no such session") is None
