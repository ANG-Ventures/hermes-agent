"""The bookkeeping verdicts of a wake helper, behind its chat's ``wide_actions`` switch (t_c9994094).

Real temp board, real claims through ``dispatch``, the real executor. Stand-ins: the GitHub reads and hermes-home's three
closer scripts, which are files in the temp root that answer what a test wrote for them and log how they were called.
"""
from __future__ import annotations

import asyncio
import json
import time

import pytest

from gateway import kanban_boomerang_wake as ah
from gateway import kanban_boomerang_yes as yes
from gateway import kanban_wake_carry as carry
from gateway import kanban_wake_wide as wide
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_external_survivor as external
from hermes_cli import kanban_work_obligations as obligations
from hermes_constants import get_default_hermes_root, get_hermes_home
from tests.gateway._kanban_wake_tick import tick
from tests.waiting import async_wait_until
from tests.gateway.test_kanban_boomerang_wake_dispatch import (  # noqa: F401
    REPO, _card, _claimed_entry, _park_return, _raw_event, _run, _sub, _verdict, _worker_close, env as wake_env,
)

PR = 71
ITEM = "- fix the other caller"
SCRIPT = """import json, pathlib, sys
import yaml   # the closer reads its switches with it, and without it answers otherwise
here = pathlib.Path(__file__)
with open(here.with_suffix(".calls"), "a") as log:
    log.write(json.dumps(sys.argv[1:]) + "\\n")
answer = json.loads(here.with_suffix(".answer").read_text())
print(answer["out"])
sys.exit(answer["rc"])
"""
CLOSER, PROSE, FOLLOW_UPS = "kanban-review-merge-pass.py", "prose_read_gate.py", "lib/close_receipts.py"


class Rig:
    def __init__(self, env):
        self.env, self.mp, self.prs, self.branch = env, env["monkeypatch"], {}, None
        self.sid = env["group"].session_id
        self.mp.setattr(yes, "pr_read_fn", lambda repo, n: self.prs.get(int(n)))
        self.mp.setattr(external, "_query", self._github)
        token = get_default_hermes_root() / "kanban" / "operator-token"
        token.parent.mkdir(parents=True, exist_ok=True)
        token.write_text("wide-test-token")
        self.mp.setenv(kb.OPERATOR_TOKEN_ENV, "wide-test-token")
        for name in (CLOSER, PROSE, FOLLOW_UPS):
            self.says(name, "")
        self.pr("merged")
        self.switch(True)

    def _github(self, args):
        """The board's own read of a PR. Its head branch names the card unless the test set ``branch``."""
        return json.dumps({"state": "closed", "merged": True, "merge_commit_sha": "e" * 40, "title": "fix",
                           "body": f"see {self.tid}", "head": {"sha": "d" * 40, "ref": self.branch or f"w/{self.tid}"}})

    def _script(self, name):
        return get_default_hermes_root() / "scripts" / name

    def says(self, name, out, rc=0):
        path = self._script(name)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(SCRIPT)
        path.with_suffix(".answer").write_text(json.dumps({"out": out, "rc": rc}))

    def calls(self, name):
        log = self._script(name).with_suffix(".calls")
        return [json.loads(ln) for ln in log.read_text().splitlines()] if log.exists() else []

    def closer_says(self, tid, answer):
        self.says(CLOSER, f"DRY-RUN review-merge-pass:\n  {tid} | card | {answer}")

    def pr(self, state, n=PR):
        self.prs[n] = {"state": state, "draft": False, "head": "d" * 40}

    def switch(self, value, **window):
        cfg = {"delegation": {"boomerang": {"wake_child": {"wide_actions": {} if value is None else {self.sid: value}}}}}
        if window:
            cfg["kanban"] = {"wake_window": window}
        (get_hermes_home() / "config.yaml").write_text(json.dumps(cfg))   # quoted: YAML 1.1 reads some session ids as a float

    def mechanical(self, status="review", **payload):
        """A card with a merged PR on record, its closer content, and one report on it."""
        tid = self.tid = _card(self.env)
        with kb.connect_closing() as conn, kb.write_txn(conn):
            conn.execute("UPDATE tasks SET status = ?, result = ? WHERE id = ?", (status, f"PR {REPO}#{PR}", tid))
        _raw_event(tid, "mechanical_wake", {
            "by": "card-mechanical-wake", "source": "review-hold", "episode": f"review-hold-landed:{REPO}#{PR}",
            "repo": REPO, "pr": PR, "text": "merged", **payload})
        self.closer_says(tid, "WOULD-CLOSE")
        return tid, _claimed_entry(self.env, tid, row="mechanical_wake", kind="mechanical_wake")

    def job(self, **kw):
        """A card whose finished job left an open obligation."""
        tid = self.tid = _card(self.env)
        with kb.connect_closing() as conn:
            own, _ = obligations.open_obligation(conn, tid, "detached:r1", job_name="job")
        with kb.connect_closing() as conn, kb.write_txn(conn):
            conn.execute("UPDATE tasks SET status = ?, result = ? WHERE id = ?",
                         (kw.pop("status", "review"), f"PR {REPO}#{PR}", tid))
        _raw_event(tid, "mechanical_wake", {"by": "card-mechanical-wake", "source": "detached-run", "rc": "0",
                                            "episode": "detached:r1", "text": "job rc=0", **kw})
        self.closer_says(tid, "WOULD-CLOSE")
        return tid, _claimed_entry(self.env, tid, row="mechanical_wake", kind="mechanical_wake"), own.id


@pytest.fixture
def rig(request):
    return Rig(request.getfixturevalue("wake_env"))


def _do(entry, action, **kw):
    return ah.execute_verdict(entry, _verdict(entry, action, **kw), state=ah.BoomerangWakeState())


def _status(tid):
    with kb.connect_closing() as conn:
        return kb.get_task(conn, tid).status


def _comments(tid):
    with kb.connect_closing() as conn:
        return [(c.author, c.body) for c in kb.list_comments(conn, tid)]


def _comment(tid, body):
    with kb.connect_closing() as conn:
        kb.add_comment(conn, tid, "default", body)


def _open_obligations(tid):
    with kb.connect_closing() as conn:
        return [ob.id for ob in obligations.list_obligations(conn, task_id=tid, open_only=True)]


def _passed_on(res, tid, needle, status="review"):
    assert res.get("surface") and needle in res["degraded"] and needle in res["detail"], res
    assert _status(tid) == status


# --- the switch ----------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("value", [None, False, "true", 1])
def test_without_a_plain_true_brief_and_executor_are_todays(rig, value):
    rig.switch(value)
    for row, table in ah.ALLOWED.items():
        entry = {"row": row, "home_chat_sid": rig.sid, "task_id": "t_1", "delegation_id": "del-1", "verdict_nonce": "n"}
        goal = ah.build_goal(entry)
        assert f"allowed actions: {', '.join(sorted(table))}.\n" in goal
        assert "For this chat you may also" not in goal
    tid, entry = rig.mechanical()
    for action in sorted(wide.ACTIONS):
        res = _do(entry, action)
        assert not res["ok"] and "unknown action" in json.dumps(res), res
    assert _status(tid) == "review" and not _comments(tid) and not rig.calls(CLOSER)


def test_an_absent_block_or_another_chats_key_is_off(rig):
    (get_hermes_home() / "config.yaml").write_text("{}")
    assert not wide.on({"home_chat_sid": rig.sid})
    rig.switch(True)
    assert wide.on({"home_chat_sid": rig.sid}) and not wide.on({"home_chat_sid": "another"}) and not wide.on({})


@pytest.mark.parametrize("current,on", [(False, False), (None, False), (True, True)])
def test_the_chat_decides_and_not_an_older_session_that_the_card_holds(rig, current, on):
    chats = {"old": not on, **({} if current is None else {"current": current})}
    (get_hermes_home() / "config.yaml").write_text(json.dumps(
        {"delegation": {"boomerang": {"wake_child": {"wide_actions": chats}}}}))
    assert wide.on({"home_chat_sid": "current", "home_sid": "old"}) is on
    assert not wide.on({"home_chat_sid": "", "home_sid": "old"})   # no live chat


def test_a_card_of_a_chats_older_session_is_off_when_the_chat_is(rig):
    tid, entry = rig.mechanical()
    entry = ah.BoomerangWakeState().update_claim(entry["key"], home_sid="old")
    (get_hermes_home() / "config.yaml").write_text(json.dumps(
        {"delegation": {"boomerang": {"wake_child": {"wide_actions": {"old": True, rig.sid: False}}}}}))
    assert "For this chat you may also" not in ah.build_goal(entry)
    assert not _do(entry, "note")["ok"] and not _comments(tid)


def test_a_config_that_is_broken_now_is_off(rig):
    tid, entry = rig.mechanical()
    assert wide.on(entry)
    (get_hermes_home() / "config.yaml").write_text("delegation: [")
    assert not wide.on(entry) and not _do(entry, "note")["ok"] and not _comments(tid)


def test_a_card_that_holds_its_chats_session_key_follows_the_chats_switch(rig):
    rig.switch(True, straight_to_chat=["detached-run-ok"])
    key, tid = rig.env["group"].session_key, _card(rig.env)
    with kb.connect_closing() as conn, kb.write_txn(conn):
        conn.execute("UPDATE tasks SET session_id = ? WHERE id = ?", (key, tid))
    _raw_event(tid, "mechanical_wake", {"source": "detached-run", "episode": "detached:r1", "rc": "0", "text": "job"})
    tick(rig.env)
    [entry] = rig.env["dispatched"]
    assert entry["home_sid"] == key
    assert "- close: " in ah.build_goal(entry) and _do(entry, "note")["ok"]


@pytest.mark.parametrize("row", sorted(wide.ADDED))
def test_the_brief_names_what_the_switch_adds(rig, row):
    goal = ah.build_goal({"row": row, "home_chat_sid": rig.sid, "task_id": "t_1", "delegation_id": "d", "verdict_nonce": "n"})
    assert f"allowed actions: {', '.join(sorted(ah.ALLOWED[row] | wide.ADDED[row]))}.\n" in goal
    assert {a for a in wide.ACTIONS if f"\n- {a}: " in goal} == wide.ADDED[row]


@pytest.mark.parametrize("row", sorted(wide.ADDED))
def test_a_lean_helper_reads_the_added_actions_after_the_rule_that_refuses_any_other(rig, row):
    entry = {"row": row, "home_chat_sid": rig.sid, "task_id": "t_1", "delegation_id": "d", "verdict_nonce": "n"}
    goal = ah.lean_goal(entry)
    assert goal.index("Any other action is refused") < goal.index("these lines win") < goal.index("\n- drop_followup: ")
    rig.switch(None)
    assert "For this chat you may also" not in ah.lean_goal(entry)


def test_an_action_of_another_row_stays_refused(rig):
    tid = _card(rig.env)
    _worker_close(tid)
    entry = _claimed_entry(rig.env, tid)
    res = _do(entry, "close")
    assert res.get("refused") and res["reason"] == "action not allowed for completed"


def test_the_switch_is_read_at_the_verdict(rig):
    tid, entry = rig.mechanical()
    rig.switch(None)
    assert not _do(entry, "close")["ok"] and _status(tid) == "review"


@pytest.mark.parametrize("value,helpers", [(True, 1), (None, 0)])
def test_the_chats_key_wins_over_the_straight_to_chat_list(rig, value, helpers):
    rig.switch(value, straight_to_chat=["detached-run-ok"])
    tid = _card(rig.env)
    _raw_event(tid, "mechanical_wake", {"source": "detached-run", "episode": "detached:r1", "rc": "0", "text": "job"})
    tick(rig.env)
    assert len(rig.env["dispatched"]) == helpers


# --- close ---------------------------------------------------------------------------------------------------------

def test_close_asks_the_closer_and_closes(rig):
    tid, entry = rig.mechanical()
    res = _do(entry, "close", summary="merged and live")
    assert res["ok"], res
    assert _status(tid) == "done"
    assert rig.calls(CLOSER) == [["--dry-run", "--pr", f"{REPO}#{PR}"]]
    assert [c[2:] for c in rig.calls(PROSE)] == [[tid, REPO, str(PR), "d" * 40]]
    assert any(a == ah.AUTHOR and "close: merged and live" in b and f"PR {REPO}#{PR}" in b for a, b in _comments(tid))


@pytest.mark.parametrize("answer", [
    "HELD-ACCEPTANCE: comment 9 'waiting on'", "WOULD-HOLD (LIVE-EVIDENCE)", f"{REPO}#72 DIRTY; WOULD-HOLD (NOT LIVE)"])
def test_a_closer_that_says_no_passes_the_event_on_in_its_words(rig, answer):
    tid, entry = rig.mechanical()
    rig.closer_says(tid, answer)
    _passed_on(_do(entry, "close"), tid, f"the card closer says: {answer}")


def test_a_silent_or_broken_closer_is_no_permission(rig):
    tid, entry = rig.mechanical()
    rig.says(CLOSER, "")
    _passed_on(_do(entry, "close"), tid, "gives no verdict on this card")
    tid, entry = rig.mechanical()
    rig.says(CLOSER, "", rc=75)
    _passed_on(_do(entry, "close"), tid, "failed, rc 75")
    tid, entry = rig.mechanical()
    rig._script(CLOSER).unlink()
    _passed_on(_do(entry, "close"), tid, "not installed")


def test_an_unread_prose_pr_is_passed_on(rig):
    tid, entry = rig.mechanical()
    rig.says(PROSE, "hold 0\n[closer] merged on GitHub, awaiting operator read")
    _passed_on(_do(entry, "close"), tid, "awaiting operator read")


@pytest.mark.parametrize("state,needle", [("open", "is open"), (None, "could not be read"), ("closed", "names none")])
def test_close_needs_every_pr_settled_and_one_merged(rig, state, needle):
    tid, entry = rig.mechanical()
    rig.pr(state) if state else rig.prs.clear()
    _passed_on(_do(entry, "close"), tid, needle)
    assert not rig.calls(CLOSER)


def test_close_refuses_an_operators_marks(rig):
    tid, entry = rig.mechanical()
    with kb.connect_closing() as conn, kb.write_txn(conn):
        conn.execute("UPDATE tasks SET body = 'operator-read: required' WHERE id = ?", (tid,))
    with kb.connect_closing() as conn, pytest.raises(wide.Refused, match="operator-read: required"):
        wide.plan(kb, conn, entry, {"action": "close", "summary": "x"})
    tid, entry = rig.mechanical()
    _comment(tid, "merge-hold: I read this first")
    with kb.connect_closing() as conn, pytest.raises(wide.Refused, match="merge-hold"):
        wide.plan(kb, conn, entry, {"action": "close", "summary": "x"})
    assert _status(tid) == "review" and not rig.calls(CLOSER)


def test_close_refuses_a_card_whose_hold_row_is_open(rig):
    tid, entry = rig.mechanical()
    rig.mp.setattr("hermes_cli.kanban_records_pr_state.card_held", lambda _conn, card: card == tid)
    _passed_on(_do(entry, "close"), tid, "merge-hold")
    assert not rig.calls(CLOSER)


def test_close_takes_only_a_card_in_review(rig):
    tid, entry = rig.mechanical(status="blocked")
    _passed_on(_do(entry, "close"), tid, "this one is blocked", status="blocked")


def test_close_never_starts_a_waiting_card(rig):
    tid, entry = rig.mechanical()
    with kb.connect_closing() as conn:
        child = kb.create_task(conn, title="next", assignee="worker", parents=[tid])
    with kb.connect_closing() as conn, pytest.raises(wide.Refused, match=f"could start {child}"):
        wide.plan(kb, conn, entry, {"action": "close", "summary": "x"})
    assert _status(child) == "todo"


def _parked_card(how, tid, board=None, kind="card_done"):
    """A worker's card whose park ends when ``tid`` is done (or, by ``kind``, when that obligation is resolved), said in
    one of the ways the unblock sweep acts on."""
    spec = f"unblock_when: {kind}:{tid}"
    with kb.connect_closing(board=board) as conn:
        card = kb.create_task(conn, title="next", assignee="worker", body=spec if how == "body" else None)
        if how in ("deferred", "body"):
            assert kb.block_task(conn, card, reason=f"waits\n{spec}" if how == "deferred" else "waits", kind="deferred",
                                 until=int(time.time()) + 3600)
        else:
            reason = f"waits\n{spec.replace('done:', 'done:default:') if how == 'board' else spec}"
            assert kb.block_task(conn, card, reason="waits" if how == "comment" else reason, kind="capability")
        if how == "comment":
            kb.add_comment(conn, card, "apollo", spec)
    return card


@pytest.mark.parametrize("how", ["reason", "board", "comment", "deferred", "body"])
def test_close_never_starts_a_card_that_is_parked_on_this_one(rig, how):
    tid, entry = rig.mechanical()
    card = _parked_card(how, tid)
    before = _status(card)
    _passed_on(_do(entry, "close"), tid, f"could start {card}")
    assert _status(card) == before in ("blocked", "scheduled")


def test_close_never_starts_a_card_that_another_board_parked_on_this_one(rig):
    kb.create_board("other")
    tid, entry = rig.mechanical()
    card = _parked_card("reason", tid, board="other")
    _passed_on(_do(entry, "close"), tid, f"could start other:{card}")


def test_close_reads_a_declared_wait(rig):
    from hermes_cli import kanban_db_waits as waits

    rig.mp.setattr(waits, "mode", lambda: "on")
    tid, entry = rig.mechanical()
    card = _parked_card("reason", "t_00000000")
    with kb.connect_closing() as conn, kb.write_txn(conn):
        waits.open_wait(conn, card, scope="park", kind="card_done", target=f"default:{tid}")
    _passed_on(_do(entry, "close"), tid, f"could start {card}")


def test_close_is_refused_when_a_board_cannot_be_read_and_not_by_a_park_on_another_card(rig):
    tid, entry = rig.mechanical()
    _parked_card("reason", "t_00000000")
    with kb.connect_closing() as conn:
        assert kb.unblock_task(conn, _parked_card("reason", tid))   # it waits no more
    kb.create_board("other")
    path = get_default_hermes_root() / "kanban" / "boards" / "other" / "kanban.db"
    good = path.read_bytes()
    path.write_bytes(b"no board")
    _passed_on(_do(entry, "close"), tid, "could not be read")
    path.write_bytes(good)
    assert _do(entry, "close")["ok"] and _status(tid) == "done"


def _while_the_closer_runs(rig, act):
    """``act`` happens after the first checks of a close and before the closer has answered."""
    real = wide._closer_agrees

    def slow(*args):
        act()
        return real(*args)

    rig.mp.setattr(wide, "_closer_agrees", slow)


def _linked_card(tid):
    with kb.connect_closing() as conn:
        return kb.create_task(conn, title="next", assignee="worker", parents=[tid])


@pytest.mark.parametrize("waits", ["parked", "other board", "linked"])
def test_close_sees_a_card_that_came_to_wait_while_the_closer_ran(rig, waits):
    tid, entry, ob = rig.job()
    came = []
    if waits == "other board":
        kb.create_board("other")
    _while_the_closer_runs(rig, lambda: came.append(
        _linked_card(tid) if waits == "linked" else
        _parked_card("reason", tid, board="other" if waits == "other board" else None)))
    _passed_on(_do(entry, "close", resolve_obligation="it is merged"), tid, "could start ")
    assert rig.calls(CLOSER) and came and _open_obligations(tid) == [ob]   # nothing was written


def test_close_settles_the_jobs_obligation_only_when_told_to(rig):
    tid, entry, ob = rig.job()
    _passed_on(_do(entry, "close"), tid, f"open obligation: {ob}")
    tid, entry, ob = rig.job()
    assert _do(entry, "close", resolve_obligation="the job's PR is merged")["ok"]
    assert _status(tid) == "done" and not _open_obligations(tid)


def test_a_close_whose_obligation_cannot_be_resolved_leaves_the_card_in_review(rig):
    tid, entry, ob = rig.job()
    rig.mp.delenv(kb.OPERATOR_TOKEN_ENV)   # no operator proof: the board refuses ``dropped:``
    _passed_on(_do(entry, "close", resolve_obligation="it is merged"), tid, "no operator proof")
    assert _open_obligations(tid) == [ob]


def test_a_close_refused_after_the_obligation_says_so(rig):
    tid, entry, ob = rig.job()
    rig.mp.setattr(kb, "complete_task", lambda *_a, **_k: False)
    _passed_on(_do(entry, "close", resolve_obligation="it is merged"), tid, f"obligation {ob} is already resolved")


def test_a_pr_that_only_mentions_the_card_does_not_close_it(rig):
    tid, entry, ob = rig.job()
    rig.branch = "somebody/else"
    _passed_on(_do(entry, "close", resolve_obligation="it is merged"), tid, "cannot tie the merged PR to this card")
    assert _open_obligations(tid) == [ob]


def test_close_keeps_a_second_obligation(rig):
    tid, entry, _ = rig.job()
    with kb.connect_closing() as conn:
        other, _ = obligations.open_obligation(conn, tid, "detached:r2")
    with kb.connect_closing() as conn, pytest.raises(wide.Refused, match=other.id):
        wide.plan(kb, conn, entry, {"action": "close", "summary": "x", "resolve_obligation": "done"})


def test_a_card_that_moved_while_the_closer_answered_is_not_closed(rig):
    tid, entry = rig.mechanical()
    real = wide.plan

    def slow(*args):
        made = real(*args)
        _raw_event(tid, "changes_requested", {"reason": "not yet"})
        return made

    rig.mp.setattr(wide, "plan", slow)
    res = _do(entry, "close")
    assert not res["ok"] and res["reason"] in ah._SUPERSEDE_REASONS and _status(tid) == "review"


def test_a_board_that_refuses_passes_its_words_on(rig):
    tid, entry = rig.mechanical()

    def refuse(*_a, **_k):
        raise RuntimeError("the board says no")

    rig.mp.setattr(kb, "complete_task", refuse)
    _passed_on(_do(entry, "close"), tid, "the board says no")


# --- park ----------------------------------------------------------------------------------------------------------

def _parked(tid):
    with kb.connect_closing() as conn:
        row = conn.execute("SELECT status, next_eligible_at FROM tasks WHERE id = ?", (tid,)).fetchone()
        reason = [e.payload for e in kb.list_events(conn, tid) if e.kind == "scheduled"][-1]["reason"]
    return row[0], row[1], reason


def test_park_comes_back_to_review(rig):
    tid, entry = rig.mechanical()
    assert _do(entry, "park", summary="waits for #72", park={"until": "+6h", "unblock_when": f"pr_merged:{REPO}#72"})["ok"]
    status, at, reason = _parked(tid)
    assert status == "scheduled" and abs(at - time.time() - 6 * 3600) < 60
    assert reason.splitlines()[1] == f"unblock_when: pr_merged:{REPO.lower()}#72"
    with kb.connect_closing() as conn:
        assert kb.wake_due_scheduled(conn, now=at + 1) == [tid]
    assert _status(tid) == "review"


@pytest.mark.parametrize("park,needle", [
    (None, "no time"), ({"unblock_when": "card_done:t_12345678"}, "no time"), ({"until": "soon"}, "does not take"),
    ({"until": "2020-01-01T00:00:00"}, "in the past"), ({"until": "+6h", "unblock_when": "ruling:t_1-x"}, "a helper's park"),
    ({"until": "+6h", "unblock_when": "pr_merged:nonsense"}, "does not take"),
    ({"until": "+6h", "unblock_when": "card_done:t_1\nunblock_when: x:y"}, "a helper's park")])
def test_park_needs_an_end_the_board_takes(rig, park, needle):
    tid, entry = rig.mechanical()
    _passed_on(_do(entry, "park", park=park), tid, needle)


def test_park_has_no_early_end_that_the_helper_may_not_choose(rig):
    from hermes_cli.kanban_db_waits import _early_exits

    tid, entry = rig.mechanical()
    with kb.connect_closing() as conn:
        said = {"action": "park", "summary": "soak; unblock_when\t: event:ready", "park": {"until": "+6h"}}
        made = wide.plan(kb, conn, entry, said)
        assert not _early_exits(int(time.time()), made.reason, None)
    with kb.connect_closing() as conn, kb.write_txn(conn):
        conn.execute("UPDATE tasks SET body = 'unblock_when: event:ready' WHERE id = ?", (tid,))
    with kb.connect_closing() as conn, pytest.raises(wide.Refused, match="would end this park on event"):
        wide.plan(kb, conn, entry, said)
    assert _status(tid) == "review"


def test_park_never_takes_a_card_that_would_return_to_a_worker(rig):
    tid, entry = rig.mechanical(status="blocked")
    _passed_on(_do(entry, "park", park={"until": "+6h"}), tid, "could come back to a worker", status="blocked")


def test_a_park_that_ran_out_can_be_parked_again(rig):
    tid = _card(rig.env)
    _park_return(tid)
    entry = _claimed_entry(rig.env, tid, row="review_park_return", kind="review_requested")
    assert _do(entry, "park", park={"until": "+1d"}, summary="the soak needs a day more")["ok"]
    assert _parked(tid)[0] == "scheduled"


# --- resolve_obligation, drop_followup, note -------------------------------------------------------------------------

def test_resolve_settles_the_finished_jobs_own_obligation_and_nothing_else(rig):
    tid, entry, ob = rig.job(status="blocked")
    with kb.connect_closing() as conn:
        other, _ = obligations.open_obligation(conn, tid, "detached:r2")
    entry = ah.BoomerangWakeState().get_claim(entry["key"])
    with kb.connect_closing() as conn:
        made = wide.plan(kb, conn, entry, {"action": "resolve_obligation", "summary": "the next run covers it"})
        with kb.mutation_actor(session_ids=[], profile="default", surface="gateway"):
            wide.write(kb, conn, entry, {"action": "resolve_obligation", "_plan": made}, "")
        assert obligations.get(conn, ob).resolution == "dropped: the next run covers it"
    assert _open_obligations(tid) == [other.id] and _status(tid) == "blocked"


def test_resolve_through_the_executor(rig):
    tid, entry, _ = rig.job()
    assert _do(entry, "resolve_obligation")["ok"]
    assert not _open_obligations(tid) and _status(tid) == "review"


@pytest.mark.parametrize("how", ["reason", "comment", "deferred", "body"])
@pytest.mark.parametrize("action,said", [("resolve_obligation", {}), ("close", {"resolve_obligation": "it is merged"})])
def test_resolve_never_starts_a_card_that_is_parked_on_the_obligation(rig, action, said, how):
    tid, entry, ob = rig.job()
    card = _parked_card(how, ob, kind="obligation_resolved")
    before = _status(card)
    _passed_on(_do(entry, action, **said), tid, f"could start {card}")
    assert _open_obligations(tid) == [ob] and _status(card) == before and not rig.calls(CLOSER)


def test_resolve_never_starts_the_jobs_own_card(rig):
    tid = _card(rig.env)
    with kb.connect_closing() as conn:
        own, _ = obligations.open_obligation(conn, tid, "detached:r1", job_name="job")
        assert kb.block_task(conn, tid, reason=f"job runs\nunblock_when: obligation_resolved:{own.id}", kind="capability")
    _raw_event(tid, "mechanical_wake", {"source": "detached-run", "rc": "0", "episode": "detached:r1", "text": "job"})
    entry = _claimed_entry(rig.env, tid, row="mechanical_wake", kind="mechanical_wake")
    _passed_on(_do(entry, "resolve_obligation"), tid, f"could start {tid}", status="blocked")
    assert _open_obligations(tid) == [own.id]


def test_close_sees_a_card_that_was_parked_on_the_obligation_while_the_closer_ran(rig):
    tid, entry, ob = rig.job()
    _while_the_closer_runs(rig, lambda: _parked_card("reason", ob, kind="obligation_resolved"))
    _passed_on(_do(entry, "close", resolve_obligation="it is merged"), tid, "could start ")
    assert _open_obligations(tid) == [ob]


def test_resolve_is_not_refused_by_a_park_on_another_obligation(rig):
    tid, entry, _ = rig.job()
    _parked_card("reason", "ob_000000000000", kind="obligation_resolved")
    assert _do(entry, "resolve_obligation")["ok"] and not _open_obligations(tid)


def test_resolve_refuses_an_event_without_a_job_and_a_held_one(rig):
    tid, entry = rig.mechanical()
    _passed_on(_do(entry, "resolve_obligation"), tid, "no obligation of one finished job")
    tid, entry, ob = rig.job()
    with kb.connect_closing() as conn, kb.write_txn(conn):
        conn.execute("UPDATE obligations SET state = 'open_claimed' WHERE id = ?", (ob,))
    _passed_on(_do(entry, "resolve_obligation"), tid, "is open_claimed")


def _finished(rig):
    tid = _card(rig.env)
    _worker_close(tid, f"done\nfollow-ups:\n{ITEM}\nfriction: none")
    rig.says(FOLLOW_UPS, f"1 follow-up(s) of run 1 without a card or a reason\n{ITEM}\nCard or drop each one")
    return tid, _claimed_entry(rig.env, tid)


def test_drop_writes_one_comment_in_the_closers_form(rig):
    tid, entry = _finished(rig)
    assert _do(entry, "drop_followup", drops=[{"item": ITEM, "why": "done in the same PR"}])["ok"]
    [(author, body)] = _comments(tid)
    assert author == yes.APPROVE_BY and f"{ITEM} dropped -- done in the same PR" in body.splitlines()
    # Unmarked, an operator's comment ends the closer's hold after an operator's park.
    assert body.startswith(ah.MARKER)


@pytest.mark.parametrize("drops,needle", [
    (None, "names no follow-up"), ([{"item": ITEM, "why": "not needed"}], "3 or more words"),
    ([{"item": "- something else", "why": "done in the PR"}], "not an open follow-up"), (["x"], "not an open follow-up"),
    ([{"item": ITEM, "why": "done in the PR"}, {"item": "- other", "why": "done in the PR"}], "not an open follow-up")])
def test_drop_takes_only_open_items_with_a_reason(rig, drops, needle):
    tid, entry = _finished(rig)
    _passed_on(_do(entry, "drop_followup", drops=drops), tid, needle, status="done")
    assert not [b for _, b in _comments(tid) if "dropped --" in b]


def test_note_writes_one_comment(rig):
    tid, entry = _finished(rig)
    assert _do(entry, "note", summary="the handback matches the PR")["ok"]
    [(author, body)] = _comments(tid)
    assert author == ah.AUTHOR and "note: the handback matches the PR" in body


# --- a write that fails ---------------------------------------------------------------------------------------------

def _receipts(tid):
    with kb.connect_closing() as conn:
        return [e.payload["action"] for e in kb.list_events(conn, tid) if e.kind == ah.RECEIPT_KIND]


def _refuse(*_a, **_k):
    raise ValueError("the board says no")


def _refuse_receipt(mp):
    real = kb._append_event
    mp.setattr(kb, "_append_event", lambda conn, tid, kind, *args, **kw: (
        _refuse() if kind == ah.RECEIPT_KIND else real(conn, tid, kind, *args, **kw)))


@pytest.mark.parametrize("fails", ["comment", "receipt"])
@pytest.mark.parametrize("action,said", [
    ("note", {"summary": "read it"}), ("drop_followup", {"drops": [{"item": ITEM, "why": "done in the PR"}]})])
def test_a_comment_that_is_the_action_and_its_receipt_are_written_both_or_neither(rig, action, said, fails):
    tid, entry = _finished(rig)
    with rig.mp.context() as mp:
        _refuse_receipt(mp) if fails == "receipt" else mp.setattr(kb, "add_comment", _refuse)
        _passed_on(_do(entry, action, **said), tid, "the board says no", status="done")
    assert not _comments(tid) and not _receipts(tid)
    assert _do(entry, action, **said)["ok"]
    assert len(_comments(tid)) == 1 and _receipts(tid) == [action]
    assert _do(entry, action, **said).get("noop") and len(_comments(tid)) == 1


@pytest.mark.parametrize("action,said,status", [
    ("close", {"resolve_obligation": "it is merged"}, "done"), ("park", {"park": {"until": "+6h"}}, "scheduled"),
    ("resolve_obligation", {}, "review")])
def test_an_action_whose_receipt_fails_says_that_it_is_done_and_is_not_done_twice(rig, action, said, status):
    tid, entry, _ob = rig.job()
    with rig.mp.context() as mp:
        _refuse_receipt(mp)
        res = _do(entry, action, **said)
    assert not res["ok"] and f"{action} is done on the board" in res["reason"] and "the board says no" in res["reason"]
    assert _status(tid) == status and not _receipts(tid)
    with kb.connect_closing() as conn:
        before = len(kb.list_events(conn, tid))
    assert _do(entry, action, **said)["reason"] in ah._SUPERSEDE_REASONS
    with kb.connect_closing() as conn:
        assert len(kb.list_events(conn, tid)) == before


@pytest.mark.parametrize("action,fails,said", [
    ("close", "complete_task", {}), ("park", "block_task", {"park": {"until": "+6h"}})])
def test_an_action_that_the_board_refused_can_be_tried_again(rig, action, fails, said):
    tid, entry = rig.mechanical()
    with rig.mp.context() as mp:
        mp.setattr(kb, fails, _refuse)
        _passed_on(_do(entry, action, **said), tid, "the board says no")
    assert not _receipts(tid) and not _comments(tid)
    assert _do(entry, action, **said)["ok"] and _receipts(tid) == [action]


# --- every action --------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("action", sorted(wide.ACTIONS))
def test_a_stop_file_refuses_its_action_for_every_chat(rig, action):
    tid, entry, ob = rig.job()
    stop = get_hermes_home() / "state" / wide.STOP_FILES[action]
    stop.parent.mkdir(parents=True, exist_ok=True)
    stop.write_text("")
    _passed_on(_do(entry, action, park={"until": "+6h"}, drops=[{"item": ITEM, "why": "a b c"}]), tid, stop.name)
    assert _open_obligations(tid) == [ob]


@pytest.mark.parametrize("home", ["installation", "profile"])
def test_a_stop_file_counts_from_the_installation_and_from_the_profile(rig, home, tmp_path):
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override

    profile = get_default_hermes_root() / "profiles" / "second"
    state = (get_default_hermes_root() if home == "installation" else profile) / "state"
    state.mkdir(parents=True, exist_ok=True)
    (state / wide.STOP_FILES["note"]).write_text("")
    token = set_hermes_home_override(str(profile))
    try:
        with pytest.raises(wide.Refused, match="note is stopped"):
            wide._not_stopped("note")
        wide._not_stopped("park")
    finally:
        reset_hermes_home_override(token)


def test_a_stopped_resolve_also_stops_the_one_inside_a_close(rig):
    tid, entry, _ = rig.job()
    (get_hermes_home() / "state").mkdir(parents=True, exist_ok=True)
    (get_hermes_home() / "state" / wide.STOP_FILES["resolve_obligation"]).write_text("")
    _passed_on(_do(entry, "close", resolve_obligation="it is merged"), tid, wide.STOP_FILES["resolve_obligation"])


def test_a_wrong_one_time_code_and_a_moved_card_still_refuse(rig):
    tid, entry = rig.mechanical()
    assert not _do({**entry, "verdict_nonce": "other"}, "close")["ok"] and _status(tid) == "review"
    tid, entry = rig.mechanical()
    _raw_event(tid, "changes_requested", {"reason": "no"})
    res = _do(entry, "close")
    assert not res["ok"] and not res.get("surface") and _status(tid) == "review" and not rig.calls(CLOSER)


# --- the chat ------------------------------------------------------------------------------------------------------

def _carried(rig):
    return carry._read(rig.env["group"].session_key)


def test_a_finished_event_starts_no_turn_and_waits_for_the_next_message(rig):
    tid, entry = rig.mechanical()
    _run(rig.env, entry, "completed", _verdict(entry, "close", summary="merged [and] live"))
    assert _status(tid) == "done"
    assert rig.env["adapter"].handled == [] and not [s for s in rig.env["adapter"].sent if tid in s]
    got = _carried(rig)
    assert f"- helper closed {tid}: merged (and) live" in got.note.splitlines()[1] and got.ids == (entry["delegation_id"],)


def test_an_old_action_is_carried_too_and_only_with_the_switch_on(rig):
    tid, entry = rig.mechanical()
    _run(rig.env, entry, "completed", _verdict(entry, "acknowledge", summary="nothing owed"))
    assert f"helper acknowledged an event of {tid}: nothing owed" in _carried(rig).note
    rig.switch(None)
    carry._change(rig.env["group"].session_key, lambda _lines: {})
    _tid, entry = rig.mechanical()
    _run(rig.env, entry, "completed", _verdict(entry, "acknowledge", summary="nothing owed"))
    assert _carried(rig).note == ""


def test_a_refused_verdict_is_one_turn_with_the_closers_words(rig):
    tid, entry = rig.mechanical()
    rig.closer_says(tid, "WOULD-HOLD (LIVE-EVIDENCE)")
    _run(rig.env, entry, "completed", _verdict(entry, "close", summary="looks done"))
    [turn] = rig.env["adapter"].handled
    assert "WOULD-HOLD (LIVE-EVIDENCE)" in turn.text and _carried(rig).note == ""


def test_the_kept_lines_are_bounded_and_one_per_event(rig):
    for n in range(carry.LINES_MAX + 5):
        carry.add("chat", f"del-{n}", f"line {n}")
    carry.add("chat", "del-20", "again")
    got = carry._read("chat")
    assert len(got.ids) == carry.LINES_MAX and "del-0" not in got.ids and got.note.count("again") == 1


def _row(text):
    return {"role": "user", "content": "hi", "api_content": f"hi\n\n{text}"}


def test_a_line_is_kept_until_the_transcript_has_it(rig):
    carry.add("chat", "del-1", "one")
    first = carry._read("chat", [])
    assert carry._read("chat", [{"role": "user", "content": "hi"}]) == first   # the turn died, or was saved without it
    carry.add("chat", "del-2", "two")
    assert carry._read("chat", [_row(first.note)]).ids == ("del-2",)
    assert carry._read("chat", []).ids == ("del-2",)


def test_a_second_event_with_the_same_words_is_not_taken_for_the_first(rig):
    carry.add("chat", "del-1", "helper acknowledged an event of t_1: nothing owed")
    first = carry._read("chat", [])
    carry.add("chat", "del-2", "helper acknowledged an event of t_1: nothing owed")
    assert carry._read("chat", [_row(first.note)]).ids == ("del-2",)


def test_a_runtime_that_saves_no_notes_repeats_a_line_a_few_times_only(rig):
    async def turns():
        seen = 0
        while (got := await carry.peek("chat", [])).ids:
            seen += 1
            carry.rides(got)
            await async_wait_until(lambda: carry._load(carry._path())["chat"]["del-1"][1] == seen, what="the count")
        return seen

    carry.add("chat", "del-1", "one")
    assert asyncio.run(turns()) == carry.RIDES_MAX


@pytest.mark.parametrize("broken", ["unreadable", "damaged"])
def test_a_queue_that_cannot_be_read_is_not_overwritten(rig, broken):
    carry.add("first", "del-1", "one")
    path, text = carry._path(), carry._path().read_text()
    if broken == "damaged":
        path.write_text(text[:-3])
    before = path.read_bytes()
    with rig.mp.context() as mp:
        if broken == "unreadable":
            def refuse(*_a, **_k):
                raise PermissionError("no")
            mp.setattr(type(path), "read_text", refuse)
        with pytest.raises((OSError, ValueError)):
            carry.add("second", "del-2", "two")
    assert path.read_bytes() == before
