"""A wake child starts from its card as it is then, and only a real change of the card discards its answer (t_18dd13a8).

Real temp board, queue, ``run_entry`` and executor; the parent and the child are the seams.
"""
from __future__ import annotations

import asyncio

import pytest

from gateway import kanban_wake_queue as wq
from gateway.kanban_wake_disposition import AUTO, Disposition
from hermes_cli import kanban_db as kb
from tests.gateway.test_kanban_boomerang_wake_dispatch import (  # noqa: F401
    REPO, WORKER_SID, _card, _claims, _green, _human_handback, _raw_event, _verdict, ah, env as wake_env,
)
from tests.gateway.test_kanban_wake_queue import _comments, _crashed, _requeued, _wake, children, executor  # noqa: F401

_HOUSEKEEPING = [
    "heartbeat", "claim_extended", "loop_host_ended", "orphans_reaped", "worker_leftovers_reaped",
    "continuation_observed", "placement_affinity_warn", "retention_shadow", "allocation_wait",
    "dispatch_scope_partial", "dispatch_scope_unknown", "dispatch_collision_warning", "notify_suppressed"]


def _event(tid, kind, payload=None, session=None):
    with kb.connect_closing() as conn, \
            kb.mutation_actor(session_ids=[session] if session else [], profile="worker", surface="worker"), \
            kb.write_txn(conn):
        kb._append_event(conn, tid, kind, payload or {})


def _owner_comment(env, tid, body="I read it myself"):
    with kb.connect_closing() as conn, \
            kb.mutation_actor(session_ids=[env["group"].session_id], profile="default", surface="gateway"):
        kb.add_comment(conn, tid, "default", body)


def _send_back(_env, tid):
    with kb.connect_closing() as conn, kb.mutation_actor(session_ids=[], profile="default", surface="gateway"):
        ok, detail = kb.request_changes(conn, tid, reason="CI red", claimer="ci-sendback", operator="ci-sendback: CI red",
                                        operator_kind=kb.OPERATOR_KIND_MACHINE)
    assert ok, detail


def _done(_env, tid):
    with kb.connect_closing() as conn, kb.write_txn(conn):
        conn.execute("UPDATE tasks SET status = 'done' WHERE id = ?", (tid,))


@pytest.fixture
def wakes(request, monkeypatch):
    """``executor`` with free slots, so no wake waits. ``before`` runs while the parent is resolved, ``during`` while the
    child runs; ``goals`` are the briefs of the children that started."""
    env = request.getfixturevalue("executor")
    env.update(cap=5, before=lambda: None, during=lambda: None, goals=[])
    wq.QUEUE.open()

    async def parent(*_a, **_k):
        await asyncio.to_thread(env["before"])
        return object(), "fork"

    def child(_parent, goal, _mode):
        env["goals"].append(goal)
        env["during"]()
        entry = next(c for c in _claims().values() if c.get("verdict_nonce") and c["verdict_nonce"] in goal)
        return "completed", _verdict(entry, env["action"], findings=["own CI red"])

    monkeypatch.setattr(ah, "parent_resolver", parent)
    monkeypatch.setattr(ah, "run_child", child)
    return env


def _review(env, pr=3401):
    _green(env, pr)
    tid = _card(env)
    _human_handback(tid, pr)
    with kb.connect_closing() as conn:
        return tid, max(e.id for e in kb.list_events(conn, tid) if e.kind == "review_requested")


def _run(env, tid, *wakes_):
    async def go():
        for event_id, row, kind, text in wakes_:
            await _wake(env, tid, event_id, row=row, kind=kind, text=text)
        await asyncio.gather(*ah._INFLIGHT.values())

    asyncio.run(go())
    return [_claims()[ah.claim_key(None, tid, w[0])] for w in wakes_]


# --- 1: housekeeping during the child's run ---------------------------------------------------------------------

@pytest.mark.parametrize("session", [None, WORKER_SID])
@pytest.mark.parametrize("kind", _HOUSEKEEPING)
def test_a_housekeeping_event_does_not_discard_the_answer(wakes, kind, session):
    tid, event_id = _review(wakes)
    wakes["action"], wakes["during"] = "request_changes", lambda: _event(tid, kind, session=session)
    [claim] = _run(wakes, tid, (event_id, "own_repo_review_human", "review_requested", "handback"))
    assert claim["outcome"] == "request_changes"


@pytest.mark.parametrize("change", [_done, _send_back, _owner_comment])
def test_a_real_change_beside_housekeeping_still_discards_it(wakes, change):
    tid, event_id = _review(wakes)

    def during():
        _event(tid, "heartbeat", session=WORKER_SID)
        change(wakes, tid)
        _event(tid, "loop_host_ended", session=WORKER_SID)

    wakes["action"], wakes["during"] = "request_changes", during
    [claim] = _run(wakes, tid, (event_id, "own_repo_review_human", "review_requested", "handback"))
    assert (claim["outcome"], claim["reason"]) == ("superseded", "state moved")


# --- 2: the card is read again right before the child -----------------------------------------------------------

def test_a_card_that_closed_before_the_child_started_starts_none(wakes):
    tid = _card(wakes)
    event_id = _crashed(tid)
    wakes["action"], wakes["before"] = "retry", lambda: _done(wakes, tid)
    [claim] = _run(wakes, tid, (event_id, "crash_first_occurrence", "crashed", "card crashed"))
    assert wakes["goals"] == [] and (claim["outcome"], claim["reason"]) == ("dropped", "the card is done")
    assert "card crashed" in _comments(tid)[-1]


def test_a_job_report_on_a_card_that_closed_is_still_read_by_its_child(wakes):
    tid = _card(wakes)
    event_id = _raw_event(tid, "mechanical_wake", {"text": "job x rc=1"})
    wakes["action"], wakes["before"] = "surface", lambda: _done(wakes, tid)
    [claim] = _run(wakes, tid, (event_id, "mechanical_wake", "mechanical_wake", "job x rc=1"))
    [goal] = wakes["goals"]
    assert "> status done" in goal and claim["outcome"] == "surfaced" and len(wakes["adapter"].handled) == 1


def test_a_newer_wake_of_the_same_row_takes_over_one_that_did_not_start_yet(wakes, monkeypatch):
    tid, first = _review(wakes)
    second = _raw_event(tid, "review_requested", {"summary": "again"})
    wakes["action"], both = "surface", asyncio.Event()

    async def parent(_runner, entry):
        if entry["event_id"] == second:
            both.set()
            await ah._INFLIGHT[ah.claim_key(None, tid, first)]   # the older one's re-read comes first
        await both.wait()
        return object(), "fork"

    monkeypatch.setattr(ah, "parent_resolver", parent)

    async def go():
        for event_id, text in ((first, "first text"), (second, "second text")):
            assert await ah.dispatch(
                wakes["runner"], board=None, task={"id": tid, "title": "t"}, event_id=event_id, kind="review_requested",
                event_ts=0, disposition=Disposition(AUTO, "fork", 0, "own_repo_review_human"),
                wake_text=text, home_sid=wakes["group"].session_id, route={}, path="test")
        await asyncio.gather(*ah._INFLIGHT.values())

    asyncio.run(go())
    old, new = (_claims()[ah.claim_key(None, tid, e)] for e in (first, second))
    assert (old["outcome"], old["merged_into"]) == ("merged", new["key"])
    [goal] = wakes["goals"]
    assert "first text" in goal and "second text" in goal and new["outcome"] != "merged"


@pytest.mark.parametrize("state, merged", [(ah.STATE_CLAIMED, True), (ah.STATE_RUNNING, False)])
def test_a_wake_is_not_merged_into_one_whose_child_runs(wakes, state, merged):
    claims = ah.BoomerangWakeState()
    old, new = ({"key": k, "task_id": "t_1", "event_id": n, "row": "completed", "home_key": "h", "delegation_id": k,
                 "wake_text": k, "state": ah.STATE_CLAIMED, "queued_at": float(n)} for n, k in ((1, "old"), (2, "new")))
    for entry in (old, new):
        claims.claim(entry["key"], entry)
    claims.update_claim("new", state=state)

    async def go():
        wq.QUEUE.enter(new)
        return await wq._merged_into_newer(old, claims)

    assert asyncio.run(go()) is merged
    assert ("old" in claims.get_claim("new")["wake_text"]) is merged
    assert claims.get_claim("old")["state"] == (ah.STATE_TERMINAL if merged else ah.STATE_CLAIMED)


def _claim_rows(claims, *rows):
    """Claimed wakes of one card, oldest first: key -> entry."""
    out = {}
    for n, (key, row, status) in enumerate(rows, 1):
        out[key] = {"key": key, "task_id": "t_1", "event_id": n, "row": row, "status": status, "home_key": "h",
                    "delegation_id": key, "wake_text": f"<{key}>", "state": ah.STATE_CLAIMED, "queued_at": float(n)}
        claims.claim(key, dict(out[key]))
    return out


def test_two_merges_at_once_lose_no_text(wakes, monkeypatch):
    """B goes into C while A goes into B: whichever write is first, C's child or A's own still has A's text."""
    claims = ah.BoomerangWakeState()
    rows = _claim_rows(claims, ("a", "completed", "review"), ("b", "completed", "blocked"), ("c", "crash", "review"))
    real = wq._write_wait

    def write(entry, absorbed, *rest):
        if absorbed[0]["key"] == "b":   # A's merge into B lands between B's choice of C and its write
            real(rows["b"], [rows["a"]], claims, False)
        return real(entry, absorbed, *rest)

    monkeypatch.setattr(wq, "_write_wait", write)

    async def go():
        for key in ("b", "c"):
            wq.QUEUE.enter(rows[key])
        return await wq._merged_into_newer(rows["b"], claims)

    assert asyncio.run(go()) is True
    assert [claims.get_claim(k)["state"] for k in "ab"] == [ah.STATE_TERMINAL] * 2
    text = claims.get_claim("c")["wake_text"]
    assert all(text.count(f"<{k}>") == 1 for k in "abc"), text


@pytest.mark.parametrize("c_state", [ah.STATE_CLAIMED, ah.STATE_RUNNING])
def test_a_merge_into_a_wake_that_was_merged_itself_reaches_the_one_that_runs(wakes, c_state):
    """C took B before A's merge into B is written: A goes to C, or stays open when C's child can not read it."""
    claims = ah.BoomerangWakeState()
    rows = _claim_rows(claims, *((k, "completed", "review") for k in "abc"))
    assert len(wq._write_wait(rows["c"], [rows["b"]], claims, False)) == 1
    claims.update_claim("c", state=c_state)
    taken = c_state == ah.STATE_CLAIMED
    assert len(wq._write_wait(rows["b"], [rows["a"]], claims, False)) == taken
    assert ("<a>" in claims.get_claim("c")["wake_text"]) is taken
    a = claims.get_claim("a")
    assert (a["state"], a.get("merged_into")) == ((ah.STATE_TERMINAL, "c") if taken else (ah.STATE_CLAIMED, None))


@pytest.mark.parametrize("why", ["stopped", "no parent"])
def test_a_wake_that_ends_without_a_child_takes_no_older_one_any_more(wakes, monkeypatch, why):
    """The older wake asks to merge while the newer one is on its way to the owner: the owner still gets both texts."""
    tid, first = _review(wakes)
    second = _raw_event(tid, "review_requested", {"summary": "again"})
    stop = ah.BoomerangWakeState().path.parent.parent / "state" / ah.STOP_FILE
    wakes["action"], ending, older_done = "surface", asyncio.Event(), asyncio.Event()
    loop, append = [], ah.ledger_append

    def ledger(row):
        newer = _claims().get(ah.claim_key(None, tid, second)) or {}
        if row["event"] == "close" and row["delegation_id"] == newer.get("delegation_id"):
            loop[0].call_soon_threadsafe(ending.set)
            asyncio.run_coroutine_threadsafe(asyncio.wait_for(older_done.wait(), 20), loop[0]).result()
        append(row)

    async def parent(_runner, entry):
        if entry["event_id"] == first:
            await ending.wait()
        elif why == "stopped":
            stop.parent.mkdir(parents=True, exist_ok=True)
            stop.touch()
        else:
            raise RuntimeError("no parent")
        return object(), "fork"

    monkeypatch.setattr(ah, "parent_resolver", parent)
    monkeypatch.setattr(ah, "ledger_append", ledger)

    async def go():
        loop.append(asyncio.get_running_loop())
        for event_id, text in ((first, "first text"), (second, "second text")):
            assert await ah.dispatch(
                wakes["runner"], board=None, task={"id": tid, "title": "t"}, event_id=event_id, kind="review_requested",
                event_ts=0, disposition=Disposition(AUTO, "fork", 0, "own_repo_review_human"),
                wake_text=text, home_sid=wakes["group"].session_id, route={}, path="test")
        tasks = [ah._INFLIGHT[ah.claim_key(None, tid, e)] for e in (first, second)]
        await tasks[0]
        older_done.set()
        await tasks[1]

    asyncio.run(go())
    old, new = (_claims()[ah.claim_key(None, tid, e)] for e in (first, second))
    assert old["outcome"] != "merged" and new["state"] == ah.STATE_TERMINAL


def test_a_started_wake_does_not_hide_an_older_one_that_can_still_take_the_text(wakes):
    claims = ah.BoomerangWakeState()
    rows = _claim_rows(claims, *((k, "completed", "review") for k in "abc"))
    claims.update_claim("c", state=ah.STATE_RUNNING)

    async def go():
        for key in ("b", "c"):   # both have their slot
            wq.QUEUE._running[key] = wq._Ticket(rows[key])
        return await wq._merged_into_newer(rows["a"], claims)

    assert asyncio.run(go()) is True
    assert claims.get_claim("a")["merged_into"] == "b" and "<a>" in claims.get_claim("b")["wake_text"]


def test_the_read_before_the_start_gives_the_child_no_new_action(wakes):
    """A park return may never approve, also when its row's stop file appears while the parent is resolved."""
    tid, _event_id = _review(wakes)
    event_id = _raw_event(tid, "review_requested", {"source": ah.PARK_RETURN_SOURCE, "reviewer": "human:apollo",
                                                    "summary": f"PR {REPO}#3401"})

    def stop_the_row():
        ah.park_return_stop_file_path().parent.mkdir(parents=True, exist_ok=True)
        ah.park_return_stop_file_path().touch()

    wakes["action"], wakes["before"] = "approve", stop_the_row
    [claim] = _run(wakes, tid, (event_id, "review_park_return", "review_requested", "back from its park"))
    [goal] = wakes["goals"]
    assert claim["row"] == "review_park_return" and "allowed actions: comment_why_waits, surface" in goal
    assert claim["outcome"] not in ("approve", "approved")


@pytest.mark.parametrize("kind", ["home_moved", "session_restamped"])
def test_a_card_that_got_a_new_home_takes_no_write_from_the_old_homes_child(wakes, kind):
    tid, event_id = _review(wakes)
    wakes["action"], wakes["before"] = "request_changes", lambda: _event(tid, kind, {"session_id": "s2"}, WORKER_SID)
    [claim] = _run(wakes, tid, (event_id, "own_repo_review_human", "review_requested", "handback"))
    [goal] = wakes["goals"]
    assert (claim["outcome"], claim["reason"]) == ("superseded", "state moved") and "refuses a write" in goal


def test_a_push_before_the_start_takes_no_write_made_for_the_old_head(wakes):
    """The push writes no board event."""
    tid, event_id = _review(wakes)
    wakes["action"], wakes["before"] = "request_changes", lambda: _green(wakes, 3401, head="d" * 40)
    [claim] = _run(wakes, tid, (event_id, "own_repo_review_human", "review_requested", "handback"))
    [goal] = wakes["goals"]
    assert (claim["outcome"], claim["reason"]) == ("superseded", "state moved")
    assert "d" * 40 in goal and "refuses a write" in goal


@pytest.mark.parametrize("bodies", [["x" * 5000], [f"note {n}" for n in range(6)]])
def test_a_comment_the_child_was_not_shown_whole_still_refuses_its_write(wakes, bodies):
    tid, event_id = _review(wakes)
    wakes["action"], wakes["before"] = "request_changes", lambda: [_owner_comment(wakes, tid, b) for b in bodies]
    [claim] = _run(wakes, tid, (event_id, "own_repo_review_human", "review_requested", "handback"))
    [goal] = wakes["goals"]
    assert "Not all of the new text is shown here" in goal and "refuses a write" in goal
    assert (claim["outcome"], claim["reason"]) == ("superseded", "state moved")


def _attach(_env, tid):
    with kb.connect_closing() as conn:
        kb.add_attachment(conn, tid, filename="report.md", stored_path="/x/report.md", uploaded_by="worker")


def _new_result(_env, tid):
    _event(tid, "edited", {"fields": ["result", "summary"], "summary": "withdrawn"})


@pytest.mark.parametrize("change", [_attach, _new_result])
def test_a_change_the_brief_only_names_still_refuses_the_write(wakes, change):
    tid, event_id = _review(wakes)
    wakes["action"], wakes["before"] = "request_changes", lambda: change(wakes, tid)
    [claim] = _run(wakes, tid, (event_id, "own_repo_review_human", "review_requested", "handback"))
    [goal] = wakes["goals"]
    assert "Not all of the new text is shown here" in goal and "refuses a write" in goal
    assert (claim["outcome"], claim["reason"]) == ("superseded", "state moved")


def _edit(body, event):
    def edit(_env, tid):
        with kb.connect_closing() as conn, kb.write_txn(conn):
            conn.execute("UPDATE tasks SET body = ? WHERE id = ?", (body, tid))
            if event:
                kb._append_event(conn, tid, "edited", {"fields": ["body"]})
    return edit


@pytest.mark.parametrize("change, outcome, told", [
    (_edit("x" * 4001, True), "superseded", "Not all of the new text is shown here"),
    (_attach, "superseded", "Not all of the new text is shown here"),
    (_edit("a new prerequisite", True), "request_changes", "> a new prerequisite"),
    (_edit("a new prerequisite", False), "request_changes", "> a new prerequisite")])
def test_a_change_during_the_queue_wait_is_judged_the_same(wakes, change, outcome, told):
    """The read when the wake gets its slot must not hide it from the read before the child."""
    tid, event_id = _review(wakes)
    wakes["action"] = "request_changes"

    async def go():
        wq.QUEUE.restored = False   # no slot yet
        await _wake(wakes, tid, event_id, row="own_repo_review_human", kind="review_requested", text="handback")
        await asyncio.to_thread(change, wakes, tid)
        wq.QUEUE.open()
        await asyncio.gather(*ah._INFLIGHT.values())

    asyncio.run(go())
    [goal] = wakes["goals"]
    assert told in goal and _claims()[ah.claim_key(None, tid, event_id)]["outcome"] == outcome


def test_a_comment_before_the_start_is_shown_to_the_child_whose_answer_counts(wakes):
    tid, event_id = _review(wakes)
    wakes["action"], wakes["before"] = "request_changes", lambda: _owner_comment(wakes, tid, "seen\ncheck the lint first")
    [claim] = _run(wakes, tid, (event_id, "own_repo_review_human", "review_requested", "handback"))
    [goal] = wakes["goals"]
    assert "> comment by default: seen\n> check the lint first" in goal and "refuses a write" not in goal
    assert claim["outcome"] == "request_changes"


def test_a_card_edited_before_the_start_gives_the_child_its_new_text(wakes):
    """The edit needs no board event."""
    tid, event_id = _review(wakes)

    def edit():
        with kb.connect_closing() as conn, kb.write_txn(conn):
            conn.execute("UPDATE tasks SET body = 'line one\nanother prerequisite' WHERE id = ?", (tid,))

    wakes["action"], wakes["before"] = "surface", edit
    _run(wakes, tid, (event_id, "own_repo_review_human", "review_requested", "handback"))
    [goal] = wakes["goals"]
    assert "> line one\n> another prerequisite" in goal


def test_a_card_that_moved_before_the_start_cancels_no_child_and_takes_no_write(wakes):
    """A status change, a send-back or a new crash: the child is told, may surface, and its write is still refused."""
    tid = _card(wakes)
    event_id = _crashed(tid)
    wakes["action"], wakes["before"] = "retry", lambda: _crashed(tid)
    [claim] = _run(wakes, tid, (event_id, "crash_first_occurrence", "crashed", "card crashed"))
    [goal] = wakes["goals"]
    assert "> events since: crashed" in goal and "refuses a write" in goal
    assert claim["outcome"] == "superseded" and _requeued(tid) == 0


def test_a_sent_back_card_still_gets_its_child_told_so(wakes):
    tid, event_id = _review(wakes)
    wakes["action"], wakes["before"] = "surface", lambda: _send_back(wakes, tid)
    [claim] = _run(wakes, tid, (event_id, "own_repo_review_human", "review_requested", "handback"))
    [goal] = wakes["goals"]
    assert "(at the claim: review)" in goal and "changes_requested" in goal and claim["outcome"] == "surfaced"


def test_an_unchanged_card_adds_nothing_to_the_brief(wakes):
    tid, event_id = _review(wakes)
    wakes["action"], wakes["before"] = "surface", lambda: _event(tid, "heartbeat", session=WORKER_SID)
    _run(wakes, tid, (event_id, "own_repo_review_human", "review_requested", "handback"))
    [goal] = wakes["goals"]
    assert goal.endswith("> handback")


def test_a_card_that_cannot_be_read_again_starts_its_child_from_the_claim(wakes, monkeypatch):
    tid, event_id = _review(wakes)
    wakes["action"] = "request_changes"

    def broken(*_a, **_k):
        raise OSError("board busy")

    monkeypatch.setattr(wq, "start_check", broken)
    [claim] = _run(wakes, tid, (event_id, "own_repo_review_human", "review_requested", "handback"))
    assert len(wakes["goals"]) == 1 and claim["outcome"] == "request_changes"


# --- 3: a review reminder the owner already answered ------------------------------------------------------------

@pytest.mark.parametrize("when, children_run, outcome, reason", [
    ("before", 0, "dropped", "the review was answered"),
    ("during", 1, "stale", "operator already acted")])
def test_a_reminder_the_owner_answered_says_why_it_ended(wakes, when, children_run, outcome, reason):
    tid, _event_id = _review(wakes)
    event_id = _raw_event(tid, "review_deadman", {})
    wakes["action"], wakes[when] = "surface", lambda: _event(tid, "commented", {"author": "human:apollo"})
    [claim] = _run(wakes, tid, (event_id, "review_deadman", "review_deadman", "waiting 16 min"))
    assert (len(wakes["goals"]), claim["outcome"], claim.get("reason")) == (children_run, outcome, reason)
    assert wakes["adapter"].handled == []


def test_a_reminder_nobody_answered_still_reaches_the_owner(wakes):
    """A worker's comment is not the owner acting."""
    tid, _event_id = _review(wakes)
    event_id = _raw_event(tid, "review_deadman", {})

    def worker_comment():
        with kb.connect_closing() as conn, kb.mutation_actor(session_ids=[WORKER_SID], profile="worker", surface="worker"):
            kb.add_comment(conn, tid, "worker", "still waiting")

    wakes["action"], wakes["before"] = "surface", worker_comment
    [claim] = _run(wakes, tid, (event_id, "review_deadman", "review_deadman", "waiting 16 min"))
    assert len(wakes["goals"]) == 1 and claim["outcome"] == "surfaced" and len(wakes["adapter"].handled) == 1
