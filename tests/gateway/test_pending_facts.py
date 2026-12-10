"""Fact-only wakes get no child and no turn: a pending-facts note on the next own turn, or one digest (t_ea7c2b64).

Design note t_571f4d02 sections 1, 2, 4 and 5. Rows review_deadman (tier 1) and review_park_return in mode ``fact``:
the chat line is posted at once, the fact rides the home session's next own user row as ONE ``[pending facts]`` note
in ``api_content`` only, or ONE digest turn once a row is older than ``kanban.pending_facts.bound_minutes``.

Dispatch tests drive ONE real notifier tick (its tail runs the owner-wake tick and the reconciler) on a temp board
(tests.gateway.test_kanban_boomerang_wake_dispatch). Turn tests drive the real ``_handle_message_with_agent`` (the
proxy path through the real ``_run_agent_via_proxy``) and, for the local path, a real ``AIAgent`` with a real
``SessionDB``, given the notes exactly as ``TurnRunner`` hands them over (``agent._gateway_turn_context_notes``).
"""
from __future__ import annotations

import asyncio
import json
import logging
import threading
import time

import pytest

from gateway import kanban_boomerang_wake as ah
from gateway import kanban_pending_facts as pf
from gateway.platforms.base import MessageEvent
from hermes_cli import kanban_db as kb
from hermes_constants import get_hermes_home

from tests.gateway.test_kanban_boomerang_wake_dispatch import (  # noqa: F401  (env is a fixture)
    REPO, _card, _claims, _deadman_card, _park_return, _sub, _tick, env,
)
from tests.gateway.test_internal_event_pin_wiring import KEY, _human_source, _make_runner

#: The dispatch fixture (``env``) writes these rows. review_park_return ships ``fact``; review_deadman ships fork
#: (its fact mode is opted into here).
BOOMERANG_ROWS_CONFIG = "    review_deadman: fact\n"

PERSON = "can you look at the PR again? — line two\nwith ünïcode"


def _config(text: str) -> None:
    (get_hermes_home() / "config.yaml").write_text(text, encoding="utf-8")


def _rows_mode(**modes) -> None:
    _config("kanban:\n  boomerang_wake_rows:\n" + "".join(f"    {k}: {v}\n" for k, v in modes.items()))


def _seed(session_key=KEY, task_id="t_0000aaaa", *, row="review_deadman", written_at=None, text=None):
    return pf.add(board=None, task_id=task_id, row=row, event_id=1, kind=row, text=text or f"fact about {task_id}",
                  home_sid="sid-home", route={}, status="review", session_key=session_key, now=written_at)


@pytest.fixture(autouse=True)
def _no_claims_across_tests():
    """Claims and render drops live in this process's memory (as in one gateway boot): each test is its own boot."""
    pf._CLAIMS.clear()
    pf._DROPPED.clear()
    yield
    pf._CLAIMS.clear()
    pf._DROPPED.clear()


@pytest.fixture
def fresh(monkeypatch):
    """Board-free freshness for the turn tests: nothing moved."""
    monkeypatch.setattr(pf, "fresh_fn", lambda row: None)


# --- dispatch: the three ways a row can run ------------------------------------------------------------------

def test_deadman_tier1_fact_starts_no_child_and_no_turn_and_posts_the_line_now(env):
    tid = _deadman_card(env)
    turns = _tick(env)
    assert env["dispatched"] == [], "a fact starts no child"
    assert turns == [], [t.text for t in turns]
    claim = next(c for c in _claims().values() if c["task_id"] == tid)
    assert (claim["state"], claim["outcome"], claim["row"]) == (ah.STATE_TERMINAL, "fact", "review_deadman")
    lines = [s for s in env["adapter"].sent if tid in s]
    assert len(lines) == 1 and lines[0].startswith(f"{ah.MARKER} fact: review deadman tier 1: {tid}")
    assert "no PR on the card" in lines[0]
    rows = pf.pending()
    assert [(r["task_id"], r["row"], r["session_key"]) for r in rows] == [
        (tid, "review_deadman", env["group"].session_key)]
    assert rows[0]["line_posted"] is True    # recorded after post_line: an operator home drops only a posted row


def test_park_return_fact_names_the_merged_pr(env):
    env["health"][(REPO, 3401)] = {"state": "merged", "merged": True, "failing": [], "head": "d" * 40}
    tid = _card(env)
    _sub(tid)
    _park_return(tid, result=f"PR {REPO}#3401 merged")
    turns = _tick(env)
    assert env["dispatched"] == [] and turns == []
    [row] = pf.pending()
    assert row["row"] == "review_park_return"
    assert row["text"].endswith(f"PR {REPO}#3401 merged {'d' * 40}")
    assert any(s.startswith(f"{ah.MARKER} fact: {tid} came back into review") for s in env["adapter"].sent)


@pytest.mark.parametrize("value,want", [("fork", "child"), ("true", "child"), ("turn", "turn"), ("false", "turn"),
                                        ("fact", "fact")])
def test_deadman_row_takes_fork_turn_or_fact(env, value, want):
    _rows_mode(review_deadman=value)
    tid = _deadman_card(env)
    turns = _tick(env)
    got = "child" if env["dispatched"] else ("turn" if any(tid in t.text for t in turns) else "fact")
    assert got == want
    assert bool(pf.pending()) is (want == "fact")


@pytest.mark.parametrize("value,want", [("fork", "child"), ("turn", "turn"), ("fact", "fact")])
def test_park_return_row_takes_fork_turn_or_fact_and_the_stop_file_still_overrides(env, value, want):
    _rows_mode(review_park_return=value)
    tid = _card(env)
    _sub(tid)
    _park_return(tid)
    turns = _tick(env)
    got = "child" if env["dispatched"] else ("turn" if turns else "fact")
    assert got == want


def test_park_return_stop_file_overrides_fact(env):
    stop = ah.park_return_stop_file_path()
    stop.parent.mkdir(parents=True, exist_ok=True)
    stop.write_text("", encoding="utf-8")
    tid = _card(env)
    _sub(tid)
    _park_return(tid)
    turns = _tick(env)
    assert env["dispatched"] == [] and pf.pending() == [] and len(turns) == 1


def test_the_mode_is_read_every_tick_with_no_restart(env):
    _rows_mode(review_deadman="fork")
    _deadman_card(env)
    _tick(env)
    assert len(env["dispatched"]) == 1
    _rows_mode(review_deadman="fact")
    tid = _deadman_card(env)
    _tick(env)
    assert len(env["dispatched"]) == 1 and [r["task_id"] for r in pf.pending()] == [tid]


def test_fact_on_any_other_row_reads_as_fork():
    _rows_mode(review_all_answered="fact", mechanical_wake="fact")
    assert ah.row_mode("review_all_answered") == ah.MODE_ROW_FORK
    assert ah.row_mode("mechanical_wake") == ah.MODE_ROW_FORK
    assert ah.row_mode("review_park_return") == ah.MODE_ROW_FACT   # the default


def test_review_deadman_ships_fork_and_park_return_ships_fact():
    """Fix round (t_ea7c2b64): in fact mode no why-waits comment answers a tier-1 page; 40 pages in 7 days were
    answered only by one, so review_deadman keeps fork by default and fact is an opt-in."""
    _config("")
    assert ah.row_mode("review_deadman") == ah.MODE_ROW_FORK
    assert ah.row_mode("review_park_return") == ah.MODE_ROW_FACT


def test_an_old_gateway_reads_the_string_fact_as_fork():
    """Rollback: main's ``row_enabled`` (hermes-agent ba2c01ea17, gateway/kanban_boomerang_wake.py:941),
    verbatim below, keeps a row on for anything but an explicit ``false``: ``fact`` and the new defaults fork."""
    def main_row_enabled(name: str) -> bool:   # verbatim body of main's row_enabled
        try:
            from hermes_cli.config import load_config_readonly

            rows = ((load_config_readonly() or {}).get("kanban") or {}).get("boomerang_wake_rows") or {}
            return not (isinstance(rows, dict) and rows.get(name) is False)
        except Exception:
            return True

    _config("")
    assert main_row_enabled("review_park_return") is True        # the shipped default "fact"
    _rows_mode(review_deadman="fact", review_park_return="fact")
    assert main_row_enabled("review_deadman") is True and main_row_enabled("review_park_return") is True


def test_one_pending_row_per_card(env):
    tid = _deadman_card(env)
    _tick(env)
    with kb.connect_closing() as conn:
        conn.execute("INSERT INTO task_events (task_id, kind, payload, created_at) VALUES (?,?,?,?)",
                     (tid, "review_deadman", json.dumps({"by": "kanban-review-deadman", "waiting_min": 55}),
                      int(time.time())))
    _tick(env)
    rows = pf.pending()
    assert len(rows) == 1 and rows[0]["rev"] == 2 and env["dispatched"] == []


def test_tier2_failsafe_stays_a_turn(env):
    """Tier 2 is hermes-home's direct wake of the owner session, not a ``review_deadman`` card event: no row of the
    disposition table sees it, so it is delivered as a turn while the tier-1 fact is pending."""
    from gateway.kanban_wake_disposition import classify
    from gateway.wake import deliver_wake

    tid = _deadman_card(env)
    _tick(env)
    assert pf.pending()
    adapter, group = env["adapter"], env["group"]
    asyncio.run(deliver_wake(adapter, text=f"[kanban review deadman] FAILSAFE {tid} waited 120m",
                             source=group.origin))
    assert adapter.handled and "FAILSAFE" in adapter.handled[-1].text
    assert classify("review_deadman", {}, {"boomerang_wake": 1}).row == "review_deadman"


# --- the turn path ---------------------------------------------------------------------------------------

def _capture(runner, calls: list, *, fail=False):
    """``_run_agent`` stand-in returning the row the agent persists (content clean, notes on api_content)."""
    async def fake_run_agent(**kw):
        calls.append(kw)
        notes = "\n\n".join(runner._consume_pending_turn_sidecar_notes(kw.get("session_key")))
        row = {"role": "user", "content": kw["message"]}
        if notes:
            row["api_content"] = f"{kw['message']}\n\n{notes}"
        if fail:
            return {"final_response": "", "failed": True, "error": "boom", "messages": [], "tools": [],
                    "history_offset": 0, "last_prompt_tokens": 0}
        return {"final_response": "ok", "messages": [row, {"role": "assistant", "content": "ok"}],
                "tools": [], "history_offset": 0, "last_prompt_tokens": 0}

    runner._run_agent = fake_run_agent


async def _turn(runner, text=PERSON, **kw):
    src = _human_source()
    event = MessageEvent(text=text, source=src, message_id=src.message_id, **kw)
    await runner._handle_message_with_agent(event, src, KEY, 1)


def _user_rows(runner) -> list:
    return [c.args[1] for c in runner.session_store.append_to_transcript.call_args_list
            if c.args[1].get("role") == "user"]


@pytest.mark.asyncio
async def test_a_fact_rides_the_next_turn_and_is_removed_once_the_row_is_persisted(monkeypatch, fresh):
    _seed()
    runner = _make_runner(monkeypatch)
    calls: list = []
    _capture(runner, calls)
    await _turn(runner)
    [row] = _user_rows(runner)
    assert PERSON in row["content"] and pf.NOTE_HEAD not in row["content"]
    assert row["api_content"].startswith(row["content"]) and row["api_content"].rstrip().endswith(
        "fact about t_0000aaaa")
    assert f"{pf.NOTE_HEAD} 1:" in row["api_content"]
    assert pf.pending() == []


@pytest.mark.asyncio
async def test_proxy_path_content_is_the_persons_text_and_only_api_content_carries_the_note(monkeypatch, fresh):
    from unittest.mock import patch
    from tests.gateway.test_branch_thread_context_pin import _proxy_session
    from tests.gateway.test_proxy_mode import _patch_aiohttp

    _seed()
    runner = _make_runner(monkeypatch)
    session = _proxy_session()
    monkeypatch.setenv("GATEWAY_PROXY_URL", "http://host:8642")
    monkeypatch.delenv("GATEWAY_PROXY_KEY", raising=False)
    seen: list = []

    async def _through_proxy(**kw):
        seen.append(kw["message"])
        with patch("gateway.run._load_gateway_config", return_value={}), _patch_aiohttp(session), \
                patch("aiohttp.ClientTimeout"):
            return await runner._run_agent_via_proxy(
                message=kw["message"], context_prompt=kw["context_prompt"], history=kw["history"],
                source=kw["source"], session_id=kw["session_id"], session_key=kw["session_key"],
                run_generation=kw.get("run_generation"))

    runner._run_agent = _through_proxy
    await _turn(runner)
    sent = session.captured_json["messages"][-1]["content"]
    [row] = _user_rows(runner)
    assert row["content"] == seen[0], "stored content must be byte-for-byte what the person's turn carried"
    assert pf.NOTE_HEAD not in row["content"]
    assert row["api_content"] == sent and sent.startswith(seen[0]) and f"{pf.NOTE_HEAD} 1:" in sent
    assert pf.pending() == []


def test_local_agent_path_persists_clean_content_and_the_note_only_in_api_content(tmp_path):
    """The local TurnRunner hands the staged notes to the agent as ``agent._gateway_turn_context_notes``
    (run_turn_runner.py:1798). A real AIAgent with a real SessionDB: the persisted row's ``content`` is the
    person's text byte for byte; only ``api_content`` carries the note, and that row settles the facts."""
    from unittest.mock import patch
    from tests.agent.test_tool_call_incremental_persistence import (
        _attach_real_session_db, _make_agent, _mock_response,
    )

    _seed()
    staged = pf.stage_for_turn(KEY)
    agent = _make_agent()
    db_path = tmp_path / "state.db"
    _attach_real_session_db(agent, db_path, "pf-local")
    agent.client.chat.completions.create.side_effect = [_mock_response(content="ok")]
    agent._gateway_turn_context_notes = staged["note"]
    with patch.object(agent, "_save_trajectory"), patch.object(agent, "_cleanup_task_resources"):
        agent.run_conversation(PERSON)
    agent._session_db.close()
    import sqlite3
    with sqlite3.connect(db_path) as conn:   # the stored columns themselves, no replay substitution
        rows = [{"role": r, "content": c, "api_content": a} for r, c, a in conn.execute(
            "SELECT role, content, api_content FROM messages WHERE session_id = ? AND role = 'user'", ("pf-local",))]
    assert len(rows) == 1
    assert rows[0]["content"] == PERSON
    assert rows[0]["api_content"] == PERSON + "\n\n" + staged["note"]
    assert pf.settle_turn(KEY, staged, rows) == 1 and pf.pending() == []


@pytest.mark.asyncio
async def test_a_photo_message_never_gets_the_note(monkeypatch, fresh):
    _seed()
    runner = _make_runner(monkeypatch)
    calls: list = []
    _capture(runner, calls)
    await _turn(runner, media_urls=["/tmp/photo.jpg"], media_types=["image/jpeg"])
    [row] = _user_rows(runner)
    assert pf.NOTE_HEAD not in json.dumps(row)
    assert len(pf.pending()) == 1 and pf.pending()[0]["claim"] is None
    # the next text turn carries it
    await _turn(runner)
    assert pf.NOTE_HEAD in _user_rows(runner)[-1]["api_content"] and pf.pending() == []


def test_native_image_paths_count_as_a_photo(monkeypatch, fresh):
    _seed()
    runner = _make_runner(monkeypatch)
    runner._pending_native_image_paths_by_session[KEY] = ["/tmp/x.png"]
    src = _human_source()
    got = asyncio.run(runner._hmwa_stage_pending_facts(MessageEvent(text="look", source=src), KEY))
    assert got is None and pf.pending()[0]["claim"] is None


@pytest.mark.asyncio
async def test_a_failed_turn_leaves_the_row(monkeypatch, fresh):
    _seed()
    runner = _make_runner(monkeypatch)
    _capture(runner, [], fail=True)
    await _turn(runner)
    rows = pf.pending()
    assert len(rows) == 1 and rows[0]["claim"] is None


@pytest.mark.asyncio
async def test_a_cancelled_turn_leaves_the_row(monkeypatch, fresh):
    _seed()
    runner = _make_runner(monkeypatch)

    async def cancelled(**kw):
        runner._consume_pending_turn_sidecar_notes(kw.get("session_key"))
        raise asyncio.CancelledError()

    runner._run_agent = cancelled
    with pytest.raises(asyncio.CancelledError):
        await _turn(runner)
    rows = pf.pending()
    assert len(rows) == 1 and rows[0]["claim"] is None


@pytest.mark.asyncio
async def test_a_discarded_stale_run_leaves_the_row(monkeypatch, fresh):
    _seed()
    runner = _make_runner(monkeypatch)
    _capture(runner, [])
    runner._is_session_run_current = lambda k, g: False
    await _turn(runner)
    rows = pf.pending()
    assert len(rows) == 1 and rows[0]["claim"] is None


def test_a_row_refreshed_while_claimed_is_kept(fresh):
    _seed()
    staged = pf.stage_for_turn(KEY)
    _seed(text="newer page")                     # rev 2 while the turn holds rev 1
    row = {"role": "user", "content": "x", "api_content": "x\n\n" + staged["note"]}
    assert pf.settle_turn(KEY, staged, [row]) == 0
    assert [r["text"] for r in pf.pending()] == ["newer page"]


# --- section 5: what can go wrong ------------------------------------------------------------------------

def test_restart_with_rows_pending_delivers_again_never_zero(monkeypatch, fresh):
    _seed()
    first = pf.stage_for_turn(KEY)
    assert first and pf.stage_for_turn(KEY) is None            # claimed in this boot
    monkeypatch.setattr(pf, "BOOT_ID", "a-new-boot")           # the process died before the row persisted
    again = pf.stage_for_turn(KEY)
    assert again and again["claims"] == first["claims"]       # delivered a second time, not zero
    # a row the old boot persisted but never settled is removed by the new boot's own delivery
    row = {"role": "user", "content": "x", "api_content": "x\n\n" + again["note"]}
    assert pf.settle_turn(KEY, again, [row]) == 1 and pf.pending() == []


class _Home:
    def __init__(self, key):
        self.session_key = key
        self.origin = _human_source()


def _digest_runner(monkeypatch, handled: list, *, admit=True):
    monkeypatch.setattr(pf, "_resolve", lambda runner, row: (_Home(row["session_key"] or KEY), False))

    async def deliver_turn(runner, home, text, cards):
        handled.append((home.session_key, text, cards))
        return admit

    from gateway import kanban_owner_wake as ow
    monkeypatch.setattr(ow, "deliver_turn", deliver_turn)
    return object()


def test_a_session_that_never_takes_a_turn_gets_one_digest_at_the_bound(monkeypatch, fresh):
    now = time.time()
    _seed(written_at=now - 29 * 60)
    _seed(task_id="t_0000bbbb", written_at=now - 5 * 60)
    handled: list = []
    runner = _digest_runner(monkeypatch, handled)
    assert asyncio.run(pf.tick(runner, now)) == 0 and handled == []          # 29 min: under the bound
    assert asyncio.run(pf.tick(runner, now + 61)) == 1
    [(key, text, cards)] = handled
    assert key == KEY and cards == [] and text.startswith(pf.DIGEST_HEAD)    # no card id: no coalescer
    assert "t_0000aaaa" in text and "t_0000bbbb" in text                     # every pending row, one turn
    assert asyncio.run(pf.tick(runner, now + 120)) == 0 and len(handled) == 1  # claimed: no second digest
    # the digest turn's own persisted user row removes the rows; a failed one would not
    assert pf.settle_turn(KEY, None, [{"role": "user", "content": text}], failed=True) == 0
    assert pf.settle_turn(KEY, None, [{"role": "user", "content": text}]) == 2 and pf.pending() == []


def test_a_digest_with_no_admission_receipt_releases_its_claim(monkeypatch, fresh):
    now = time.time()
    _seed(written_at=now - 31 * 60)
    handled: list = []
    runner = _digest_runner(monkeypatch, handled, admit=False)
    assert asyncio.run(pf.tick(runner, now)) == 0 and len(handled) == 1
    assert pf.pending()[0]["claim"] is None


def test_a_digest_dropped_in_this_boot_is_sent_again_after_its_ttl(monkeypatch, fresh):
    now = time.time()
    _seed(written_at=now - 31 * 60)
    handled: list = []
    runner = _digest_runner(monkeypatch, handled)
    asyncio.run(pf.tick(runner, now))
    asyncio.run(pf.tick(runner, now + 10 * 60))
    asyncio.run(pf.tick(runner, now + pf.DIGEST_CLAIM_TTL_BOUNDS * 30 * 60 + 1))
    assert len(handled) == 2


def test_two_digests_racing_claim_each_row_once(fresh):
    now = time.time()
    for i in range(6):
        _seed(task_id=f"t_0000000{i}", written_at=now - 40 * 60)
    got: list = []
    gate = threading.Barrier(2)

    def one():
        gate.wait()
        got.append(pf._claim_digest(KEY, now, 30 * 60))

    threads = [threading.Thread(target=one) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    winners = [g for g in got if g]
    assert len(winners) == 1 and len(winners[0][2]) == 6
    # a turn staging now skips every claimed row
    assert pf.stage_for_turn(KEY, now=now) is None


def test_a_card_that_moved_is_dropped_at_render_with_one_log_line(env, caplog):
    tid = _deadman_card(env)
    _tick(env)
    [row] = pf.pending()
    with kb.connect_closing() as conn, kb.write_txn(conn):
        conn.execute("UPDATE tasks SET status = 'done' WHERE id = ?", (tid,))
    with caplog.at_level(logging.INFO, logger="gateway.kanban_pending_facts"):
        assert pf.stage_for_turn(row["session_key"]) is None
    assert pf.pending() == []
    assert [r.getMessage() for r in caplog.records if "dropped at render" in r.getMessage()] == [
        f"kanban pending-facts: {tid} review_deadman dropped at render: card moved: review -> done"]


def test_a_newer_owner_comment_drops_the_fact(env):
    tid = _deadman_card(env)
    _tick(env)
    [row] = pf.pending()
    with kb.connect_closing() as conn:
        conn.execute("INSERT INTO task_comments (task_id, author, body, created_at) VALUES (?,?,?,?)",
                     (tid, "human:apollo", "looking now", int(time.time()) + 5))
    assert pf.stage_for_turn(row["session_key"]) is None and pf.pending() == []


def test_no_live_home(monkeypatch, fresh):
    """A chat home with no live session retries each tick and pages #alerts once; an operator home settles."""
    alerts: list = []
    monkeypatch.setattr(ah, "post_alerts", alerts.append)
    monkeypatch.setattr(pf, "_resolve", lambda runner, row: (None, row["home_sid"].startswith("operator:")))
    pf.add(board=None, task_id="t_0000cccc", row="review_deadman", event_id=1, kind="review_deadman", text="x",
           home_sid="sid-gone", route={}, now=time.time() - 3600)
    pf.add(board=None, task_id="t_0000dddd", row="review_deadman", event_id=2, kind="review_deadman", text="y",
           home_sid="operator:apollo", route={}, now=time.time() - 3600)
    pf.mark_posted(None, "t_0000dddd", True)
    # F105 MEDIUM: an operator home whose chat line did NOT post is not dropped; it pages like a chat home
    pf.add(board=None, task_id="t_0000eeee", row="review_deadman", event_id=3, kind="review_deadman", text="z",
           home_sid="operator:apollo", route={}, now=time.time() - 3600)
    pf.mark_posted(None, "t_0000eeee", False)
    for _ in range(pf.NOTICE_AFTER_ATTEMPTS + 2):
        assert asyncio.run(pf.tick(object())) == 0
    assert [r["task_id"] for r in pf.pending()] == ["t_0000cccc", "t_0000eeee"]
    assert len(alerts) == 1 and "t_0000cccc" in alerts[0]
    assert "t_0000eeee (chat line NOT posted)" in alerts[0] and "t_0000dddd" not in alerts[0]


# --- fix round after the outside read F105 ----------------------------------------------------------------

def test_a_corrupt_file_is_never_written_over_and_the_new_fact_goes_the_old_way(caplog, fresh):
    """F105 HIGH 1: a truncated file plus an add. The bytes are kept aside, add raises (the caller wakes as today),
    one warning names the file; staging, settle and pending read it as no rows and write nothing."""
    _seed()
    _seed(task_id="t_0000bbbb")
    p = pf.path()
    bad = p.read_bytes()[:-7]
    p.write_bytes(bad)
    assert pf.stage_for_turn(KEY) is None and pf.pending() == []
    assert pf.settle_turn(KEY, None, [{"role": "user", "content": "x"}]) == 0
    assert p.read_bytes() == bad, "a consuming path wrote over the corrupt file"
    with caplog.at_level(logging.WARNING, logger="gateway.kanban_pending_facts"):
        with pytest.raises(pf.CorruptState):
            _seed(task_id="t_0000cccc")
    [aside] = list(p.parent.glob(pf.FILENAME + ".bad-*"))
    assert aside.read_bytes() == bad and not p.exists()
    warns = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warns) == 1 and str(aside) in warns[0]
    _seed(task_id="t_0000dddd")                  # the next fact starts a new file
    assert [r["task_id"] for r in pf.pending()] == ["t_0000dddd"]


def test_a_fact_whose_pending_write_meets_a_corrupt_file_is_delivered_as_a_wake(env):
    p = pf.path()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text('{"rows": {"x|t_1": {"task_id"', encoding="utf-8")
    tid = _deadman_card(env)
    turns = _tick(env)
    claim = next(c for c in _claims().values() if c["task_id"] == tid)
    assert claim["outcome"] == "dispatch_failed"
    assert any(tid in t.text for t in turns), "the fact must reach the session the old way"
    assert list(p.parent.glob(pf.FILENAME + ".bad-*"))


def test_staging_takes_no_file_lock_and_writes_nothing(fresh):
    """F105 HIGH 2: a settle holding the file lock (its fsync) never stalls a turn start; staging writes nothing."""
    _seed()
    before = pf.path().read_bytes()
    with pf._FILE_LOCK:                                    # e.g. another session's settle in its fsync
        t0 = time.monotonic()
        got = pf.stage_for_turn(KEY)
        assert time.monotonic() - t0 < 0.5
    assert got and pf.path().read_bytes() == before


def test_a_board_that_blocks_bounds_the_turn_start_and_stalls_no_other_session(monkeypatch):
    """F105 HIGH 2: freshness reads run off-lock with a deadline; on timeout the row is delivered unchecked, and a
    second session's staging runs while the first one's board read is still blocked."""
    monkeypatch.setattr(pf, "FRESH_READ_TIMEOUT_S", 0.3)
    monkeypatch.setattr(pf, "STAGE_BOUND_S", 1.0)
    gate = threading.Event()

    def fresh(row):
        if row["task_id"] == "t_0000aaaa":
            gate.wait(10)                                  # a board that blocks
        return None

    monkeypatch.setattr(pf, "fresh_fn", fresh)
    _seed()
    _seed(session_key="other-session", task_id="t_0000bbbb")
    out: dict = {}

    def stage_a():
        t0 = time.monotonic()
        out["a"] = pf.stage_for_turn(KEY)
        out["a_s"] = time.monotonic() - t0

    th = threading.Thread(target=stage_a)
    th.start()
    time.sleep(0.05)
    t0 = time.monotonic()
    out["b"] = pf.stage_for_turn("other-session")
    b_s = time.monotonic() - t0
    th.join(5)
    gate.set()
    assert b_s < 0.25 and out["b"] and "t_0000bbbb" in out["b"]["note"]
    assert out["a_s"] < pf.STAGE_BOUND_S and out["a"] and "t_0000aaaa" in out["a"]["note"]   # delivered unchecked


def test_staging_past_its_total_bound_starts_the_turn_with_no_note(monkeypatch):
    monkeypatch.setattr(pf, "FRESH_READ_TIMEOUT_S", 0.5)
    monkeypatch.setattr(pf, "STAGE_BOUND_S", 0.2)
    gate = threading.Event()
    monkeypatch.setattr(pf, "fresh_fn", lambda row: gate.wait(10) and None)
    _seed()
    t0 = time.monotonic()
    assert pf.stage_for_turn(KEY) is None
    assert time.monotonic() - t0 < 0.5
    gate.set()
    rows = pf.pending()
    assert len(rows) == 1 and rows[0]["claim"] is None     # still owed


def test_a_running_turn_keeps_its_claim_past_the_digest_ttl(fresh):
    """F105 MEDIUM: a turn longer than the TTL that carries the note is not digested again; once its task is done
    without settling, the digest takes the rows."""
    now = time.time()
    _seed(written_at=now - 31 * 60)
    running = {"alive": True}
    staged = pf.stage_for_turn(KEY, now=now, alive=lambda: running["alive"])
    assert staged
    late = now + pf.DIGEST_CLAIM_TTL_BOUNDS * 30 * 60 + 60
    assert pf._claim_digest(KEY, late, 30 * 60) is None
    running["alive"] = False
    got = pf._claim_digest(KEY, late, 30 * 60)
    assert got and got[2] == [pf.row_key(None, "t_0000aaaa")]


@pytest.mark.asyncio
async def test_the_turn_path_claims_with_its_own_task_liveness(monkeypatch, fresh):
    _seed()
    runner = _make_runner(monkeypatch)
    seen: dict = {}
    real = pf.stage_for_turn

    def spy(*a, **kw):
        seen["alive"] = kw.get("alive")
        return real(*a, **kw)

    monkeypatch.setattr(pf, "stage_for_turn", spy)
    got = await runner._hmwa_stage_pending_facts(MessageEvent(text="hi", source=_human_source()), KEY)
    assert got and seen["alive"] is not None and seen["alive"]() is True


@pytest.mark.parametrize("value,want", [(1, 30.0), (4.9, 30.0), (0, 30.0), (5, 5.0), (45, 45.0)])
def test_bound_minutes_below_the_floor_is_the_default(value, want):
    _config(f"kanban:\n  pending_facts:\n    bound_minutes: {value}\n")
    assert pf.bound_minutes() == want
