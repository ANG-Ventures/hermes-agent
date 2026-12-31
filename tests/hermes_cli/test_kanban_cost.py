"""``hermes kanban cost``: matched, session-id-only, unmatched and mid-turn model change (t_85db6ad8)."""

import sqlite3
from types import SimpleNamespace

import pytest

from plugins.blackbox import store
from plugins.blackbox.cost import compute_turn_cost
from hermes_cli import kanban as kc
from hermes_cli import kanban_cost
from hermes_cli import kanban_db as kb

CARD = "t_0000cafe"
SONNET, OPUS = "claude-sonnet-4-5", "claude-opus-4-5"


def _usd(model, inp, out):
    return compute_turn_cost(model, "anthropic", None, [
        {"input_tokens": inp, "output_tokens": out, "provider": "anthropic", "model": model}])[0]


@pytest.fixture
def world(tmp_path):
    """One card, one profile store, an empty state.db; returns helpers that add runs, turns and calls."""
    history, spawned_ids = [], set()
    home = tmp_path / "profiles" / "coder"
    (home / "blackbox").mkdir(parents=True)
    turns = sqlite3.connect(home / "blackbox" / "turns.db")
    store._ensure_schema(turns)
    state = sqlite3.connect(home / "state.db")
    state.executescript("CREATE TABLE sessions (id, started_at); CREATE TABLE messages (id, session_id, role, content);")

    class World:
        def run(self, run_id, start, metadata=None, spawned=True, pid=None):
            history.append(SimpleNamespace(id=run_id, profile="coder", outcome="completed", started_at=start,
                                           ended_at=start + 100, metadata=metadata, worker_pid=pid))
            if spawned:
                spawned_ids.add(run_id)

        def session(self, sid, start, first):
            state.execute("INSERT INTO sessions VALUES (?,?)", (sid, start))
            state.execute("INSERT INTO messages VALUES (1,?,'user',?)", (sid, first))
            state.commit()

        def turn(self, turn_id, ts, chat_id, model=SONNET, cost=None, status=None, parent=None):
            turns.execute(
                "INSERT INTO turns (turn_id, ts_start, chat_id, model, provider, input_tokens, output_tokens,"
                " cache_read, cache_write, cost_usd, cost_status, parent_turn_id)"
                " VALUES (?,?,?,?,'anthropic',1000,100,0,0,?,?,?)",
                (turn_id, ts, chat_id, model, cost, status, parent))
            turns.commit()

        def call(self, turn_id, seq, ts, model=SONNET, inp=1000, out=100, **extra):
            row = {"turn_id": turn_id, "seq": seq, "ts": ts, "provider": "anthropic", "model": model,
                   "input_tokens": inp, "output_tokens": out, "cache_read": 0, "cache_write": 0, **extra}
            turns.execute(f"INSERT INTO turn_api_calls ({','.join(row)}) VALUES ({','.join('?' * len(row))})",
                          tuple(row.values()))
            turns.commit()

        def cost(self):
            return kanban_cost.card_cost(CARD, history, spawned_ids, root=tmp_path, now=10_000)

    yield World()
    turns.close(), state.close()


def test_matched_session_only_and_unmatched_runs(world):
    world.run(1, 1000)
    world.turn("s1:a:1", 1001, CARD)
    world.call("s1:a:1", 1, 1001)
    # run 2 was killed: calls only, no turn row; found by the session's kickoff message
    world.run(2, 2000)
    world.session("s2", 2001, f"work kanban task {CARD}")
    world.call("s2:a:1", 1, 2002)
    world.run(3, 3000)  # nothing recorded
    world.run(4, 4000, spawned=False)  # never had a worker: not listed

    report = world.cost()
    one = _usd(SONNET, 1000, 100)
    assert [r["id"] for r in report["runs"]] == [1, 2, 3]
    assert [r["cost"]["usd"] for r in report["runs"]] == pytest.approx([one, one, 0])
    text = kanban_cost.render(CARD, report)
    assert text.splitlines()[0] == kanban_cost.HEADER
    assert "run 3  coder  completed  unmatched" in text
    assert f"total  2/3 runs matched  in 2,000  out 200  cache read 0  cache write 0  ${2 * one:.2f}" in text
    assert "lower bound: 1 unmatched" in text


def test_session_id_from_run_metadata_matches_a_turn_with_no_chat_id(world):
    world.run(1, 1000, metadata={"worker_session_id": "s9"})
    world.turn("s9:a:1", 1001, "")
    world.call("s9:a:1", 1, 1001)
    assert world.cost()["runs"][0]["cost"]["usd"] == pytest.approx(_usd(SONNET, 1000, 100))


def test_model_change_mid_turn_is_priced_per_call(world):
    world.run(1, 1000)
    world.turn("s1:a:1", 1001, CARD, model=OPUS, cost=999.0)  # the row names only the last model
    world.call("s1:a:1", 1, 1001, model=SONNET)
    world.call("s1:a:1", 2, 1002, model=OPUS)
    got = world.cost()["runs"][0]["cost"]
    assert _usd(SONNET, 1000, 100) != _usd(OPUS, 1000, 100)
    assert got["usd"] == pytest.approx(_usd(SONNET, 1000, 100) + _usd(OPUS, 1000, 100))


def test_composite_parent_is_not_counted_twice_and_rowonly_turn_uses_stored_cost(world):
    world.run(1, 1000)
    world.turn("s1:a:1", 1001, CARD)
    world.call("s1:a:1", 1, 1001, sub_harness="moa:x")
    world.call("s1:a:1", 2, 1001, sub_harness="moa:x", parent_call_id=1)
    world.turn("s1:b:2", 1002, CARD, cost=1.25)  # no call rows
    got = world.cost()["runs"][0]["cost"]
    assert got["input_tokens"] == 2000
    assert got["usd"] == pytest.approx(_usd(SONNET, 1000, 100) + 1.25)


def test_no_match_at_all_is_never_zero_dollars(world):
    world.run(1, 1000)
    text = kanban_cost.render(CARD, world.cost())
    assert "total  unmatched (1/1 runs)" in text
    assert "$" not in text


def test_retry_keeps_its_recorded_session_and_boundary_turns_stay_in_their_run(world):
    # no spawned events (GC'd): the pid and the session id still mark both as worker runs
    world.run(1, 1000, spawned=False, pid=7)
    world.run(2, 1105, spawned=False, metadata={"worker_session_id": "s2"})
    world.session("s2", 1098, f"work kanban task {CARD}")  # inside run 1's trailing slack too
    world.turn("s2:a:1", 1106, "")
    world.call("s2:a:1", 1, 1106)
    world.turn("s1:a:1", 1098, CARD)  # run 1 was live; only run 2's leading slack also holds it
    world.call("s1:a:1", 1, 1098)

    one = _usd(SONNET, 1000, 100)
    assert [r["cost"]["usd"] for r in world.cost()["runs"]] == pytest.approx([one, one])


def test_delegated_children_and_grandchildren_count_toward_the_parents_run(world):
    world.run(1, 1000)
    world.turn("s1:a:1", 1001, CARD)
    world.call("s1:a:1", 1, 1001)
    for turn_id, parent in (("c1:a:1", "s1"), ("g1:a:1", "c1"), ("zz:a:1", "other")):
        world.turn(turn_id, 1002, "", parent=parent)
        world.call(turn_id, 1, 1002)
    assert world.cost()["runs"][0]["cost"]["usd"] == pytest.approx(3 * _usd(SONNET, 1000, 100))


def test_shared_session_call_with_no_turn_row_is_dated_by_the_call(world):
    world.run(1, 1000, metadata={"worker_session_id": "s1"})
    world.run(2, 1105, metadata={"worker_session_id": "s1"})
    world.call("s1:a:1", 1, 1106)
    report = world.cost()
    assert report["runs"][1]["cost"]["usd"] == pytest.approx(_usd(SONNET, 1000, 100))
    assert not report["outside"]["records"]


def test_stored_partial_cost_marks_the_total_a_lower_bound(world):
    world.run(1, 1000)
    world.turn("s1:a:1", 1001, CARD, cost=1.0, status="partial")
    assert "total is a lower bound" in kanban_cost.render(CARD, world.cost())


def test_cost_verb_reads_the_card_from_the_board(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    kb.init_db()
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="x", assignee="coder")
    assert "no worker runs" in kc.run_slash(f"cost {tid}")
    assert "is on no board" in kc.run_slash("cost t_nope0000")


def test_a_killed_run_under_a_claimed_turn_id_is_found_by_its_session(world, tmp_path, monkeypatch):
    """A claimed id (``trn_`` + hex) names no session, and a killed worker leaves calls without a turn row."""
    from agent.usage_pricing import CanonicalUsage
    from plugins.blackbox.record import TurnRecord
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "profiles" / "coder"))
    usage = CanonicalUsage(input_tokens=1000, output_tokens=100)

    def call(turn_id, seq, ts, session_id):
        store.insert_api_call(turn_id, seq, ts=ts, provider="anthropic", model=SONNET, usage=usage, sub_key=None,
                              attribution="wire", session_id=session_id)
    world.run(1, 1000)
    world.session("s1", 1001, f"work kanban task {CARD}")
    call("trn_00aa", 1, 1002, "s1")
    call("trn_00aa", 2, 1003, "s1-compacted")  # the session rotated during the turn
    call("trn_00bb", 1, 1002, "another")
    world.turn("c1:a:1", 1003, "", parent="s1")  # its delegated child
    world.call("c1:a:1", 1, 1003)
    world.run(2, 2000)
    call("trn_00cc", 1, 2001, "s2")
    assert store.insert_turn(TurnRecord(turn_id="trn_00cc", session_id="s2", ts_start=2001, chat_id=CARD))  # it ended
    world.turn("c2:a:1", 2002, "", parent="s2")
    world.call("c2:a:1", 1, 2002)

    one = _usd(SONNET, 1000, 100)
    report = world.cost()
    assert [r["cost"]["usd"] for r in report["runs"]] == pytest.approx([3 * one, 2 * one])
    assert not report["outside"]["records"] and not report["unreadable"]


def test_a_ledger_from_before_the_session_column_still_reads(world, tmp_path):
    with sqlite3.connect(tmp_path / "profiles" / "coder" / "blackbox" / "turns.db") as old:
        for table in ("turns", "turn_api_calls"):
            old.execute(f"DROP INDEX IF EXISTS idx_blackbox_{table}_session")
            if "session_id" in {row[1] for row in old.execute(f"PRAGMA table_info({table})")}:
                old.execute(f"ALTER TABLE {table} DROP COLUMN session_id")
    world.run(1, 1000, metadata={"worker_session_id": "s1"})
    world.call("s1:a:1", 1, 1001)
    world.turn("trn_00aa", 1002, CARD)
    world.call("trn_00aa", 1, 1002)
    report = world.cost()
    assert report["runs"][0]["cost"]["usd"] == pytest.approx(2 * _usd(SONNET, 1000, 100)) and not report["unreadable"]
