"""What the row readers of ``records.prs`` still answered differently from the text readers, or could not survive."""
import json
import logging
import time
from types import SimpleNamespace

import pytest

from hermes_cli import kanban_db as kb, kanban_db_dispatch as dispatch, kanban_handback_head as hh
from hermes_cli import kanban_open_pr as op, kanban_pr_owner as owner, kanban_records as records
from hermes_cli import kanban_records_prs as prs, kanban_session_closeout as session, kanban_sign_grants as grants
from hermes_cli import kanban_superseded_open as successors, kanban_verb_input as verb
from hermes_cli.kanban_pr_gate import PrRef
from tests.hermes_cli import kanban_records_board as boards

REPO = "ang-ventures/hermes-agent"
OWN, OTHER = PrRef(REPO, 22), PrRef(REPO, 11)
OPEN = SimpleNamespace(resolve=lambda *_: "OPEN", budget_exhausted=False)


@pytest.fixture
def board(tmp_path, monkeypatch):
    home = boards.isolate(tmp_path, monkeypatch)
    boards.switch(home, prs="on")
    kb.init_db()
    monkeypatch.setattr(hh, "_default_reader", lambda: lambda repo, n: {"head": str(n)})
    monkeypatch.setattr(op, "_UNREAD", set(), raising=False)
    with kb.connect_closing() as c:
        yield c, home


def card(c, *links, metadata=None, profile="worker", **kw):
    """A card with one run of ``profile`` and ``links``: (PR, role, source)."""
    tid = kb.create_task(c, title="card", assignee=profile, **kw)
    assert kb.claim_task(c, tid)
    c.execute("UPDATE task_runs SET metadata=? WHERE task_id=?", (json.dumps(metadata or {}), tid))
    prs.record_authors(c, kb.get_task(c, tid).current_run_id)   # as the hand-back that wrote the metadata would
    for ref, role, source in links:
        prs._link(c, tid, ref, role=role, source=source)
    c.commit()
    return tid


def park(c):
    tid = card(c, (OTHER, "implements", "handback"))
    card(c, (OWN, "implements", "handback"), profile="second")
    assert successors.park(c, tid, [{"closed": str(OTHER), "successor": str(OWN), "token": "SUPERSEDED-BY"}],
                           own_prs=[str(OTHER)])
    return tid


# --- who owns, routes and authored a PR ----------------------------------------------------------------

def test_the_implementer_owns_the_pr_not_the_older_helper_that_names_it(board):
    c, _ = board
    helper = card(c, (OWN, "works_on", "verb"), metadata={"pr_url": str(OWN)})
    c.execute("UPDATE tasks SET created_at=created_at-100 WHERE id=?", (helper,))
    implementer = card(c, (OWN, "implements", "handback"), profile="second")
    assert owner.pr_owner_card(c, (REPO, 22)) == implementer
    assert [row[0] for row in owner.pr_cards(c, (REPO, 22))] == [helper, implementer]


def test_a_parked_card_routes_its_successor_without_owning_it(board):
    c, _ = board
    tid = park(c)
    assert verb._routed_pr_head(c, tid) == ("22", str(OWN))
    record, error = verb.build_coverage(c, tid, findings=[], lens_specs=[], overrides=None)
    assert not error and json.loads(record)["pr"] == str(OWN)
    assert not op.implementing_refs(tid, conn=c)


def test_a_successor_another_card_took_over_is_still_routed(board):
    c, _ = board
    tid = card(c, (OWN, "implements", "handback"), (OTHER, "implements", "handback"))
    prs._correct(c, card(c, profile="second"), OWN, "implements", "", "apollo", "operator", None)
    assert successors.park(c, tid, [{"closed": str(OTHER), "successor": str(OWN), "token": "SUPERSEDED-BY"}],
                           own_prs=[str(OTHER)])
    assert verb._routed_pr_head(c, tid) == ("22", str(OWN))
    c.execute("UPDATE card_prs SET end_reason='merged' WHERE task_id=? AND number=22 AND ended_at IS NOT NULL", (tid,))
    assert verb._routed_pr_head(c, tid) == (None, None)


@pytest.mark.parametrize("source,metadata,authored", [
    ("handback", {}, True),                      # it handed the PR back itself
    ("verb", {}, True),                          # a correction that erased who implemented it, or a helper: refuse
    ("stamp", {}, False),                        # its reviewer named the PR in an approval
    ("stamp", {"pr_url": str(OWN)}, True),
    ("rebuilt", {}, False), ("rebuilt", {"own_prs": [str(OWN)]}, True)])
def test_a_helper_that_pushed_may_not_sign(board, source, metadata, authored):
    c, _ = board
    tid = card(c, (OWN, "works_on", source), metadata=metadata)
    want = {str(OWN)} if authored else set()
    assert grants.authored_pr_keys(c, ["worker"], task_id=tid) == want
    assert grants.authored_pr_keys(c, ["worker"], candidates=[str(OWN)]) == want
    assert not grants.authored_pr_keys(c, ["somebody"], task_id=tid)


def test_a_downgrade_keeps_the_author(board):
    c, _ = board
    tid = card(c, (OWN, "implements", "handback"))
    prs._correct(c, tid, OWN, "works_on", "", "apollo", "operator", None)
    assert [(r.role, r.end_reason) for r in prs.prs_for_card(tid, open_only=False, conn=c)] == [
        ("implements", "reassigned"), ("works_on", None)]
    assert grants.authored_pr_keys(c, ["worker"], task_id=tid) == {str(OWN)}
    assert not op.implementing_refs(tid, conn=c)


# --- shadow: compare, never raise, log only what differs -----------------------------------------------

def test_shadow_does_not_log_a_spelling(board, caplog):
    for old, new in (("ANG-Ventures/Hermes-Agent#22", str(OWN)), (["https://github.com/ANG-Ventures/hermes-agent/pull/22"], [OWN]),
                     ([("ANG-Ventures/hermes-agent", 22)], [(REPO, 22)]), ([OWN, OTHER], [OTHER, OWN])):
        assert op.compare_prs("t", "x", old, new) is old
    assert "record_mismatch" not in caplog.text
    op.compare_prs("t", "x", [OWN], [OTHER])
    assert "record_mismatch" in caplog.text


def test_unreadable_rows_in_shadow_leave_every_legacy_answer(board, caplog):
    c, home = board
    tid = card(c, metadata={"pr_url": str(OWN), "own_prs": [str(OWN)], "auto_routed_open_prs": [str(OWN)]})
    kb.add_comment(c, tid, "worker", f"https://github.com/{REPO}/pull/22")
    c.execute("DROP TABLE card_prs")
    c.commit()

    def answers():
        return [owner.card_pr_targets(c, tid), owner.pr_cards(c, (REPO, 22)), owner.pr_owner_card(c, (REPO, 22)),
                grants.card_pr_keys(c, tid), grants.authored_pr_keys(c, ["worker"], task_id=tid),
                verb._routed_pr_head(c, tid), kb._routed_own_prs(c, tid), kb._card_recorded_pr_refs(c, tid),
                op.find_done_with_open_pr(c, query_fn=lambda *_: {"state": "OPEN"}),
                dispatch.check_respawn_guard(c, tid, pr_state_resolver=OPEN)]
    boards.switch(home, prs="off")
    off = answers()
    boards.switch(home, prs="shadow")
    assert answers() == off and answers() == off
    lines = [r.getMessage() for r in caplog.records if "record_unreadable" in r.getMessage()]
    assert lines and len(lines) == len(set(lines))
    boards.switch(home, prs="on")
    with pytest.raises(records.RecordsUnreadable):
        dispatch.check_respawn_guard(c, tid, pr_state_resolver=OPEN)


@pytest.mark.parametrize("mode", ["off", "shadow", "on"])
def test_the_timeout_pass_outlives_unreadable_rows_unless_on(board, monkeypatch, mode):
    from tests.hermes_cli.test_kanban_timeout_handback import _running, _sig
    c, home = board
    boards.switch(home, prs=mode)
    monkeypatch.setattr(kb, "_pid_alive", lambda pid: False)
    monkeypatch.setattr(dispatch, "_gh_json", lambda path: [])
    tids = [_running(c, limit=60, started_ago=120)[0] for _ in range(2)]
    c.execute("DROP TABLE card_prs")
    c.commit()

    def tick():
        return dispatch.enforce_max_runtime(c, signal_fn=_sig, handback_fn=dispatch.timed_out_handback_pr)
    if mode == "on":
        with pytest.raises(records.RecordsUnreadable):
            tick()
        assert tick() == []   # both workers were booked before the raise: the next pass has nothing left to read
    else:
        assert sorted(tick()) == sorted(tids)
    assert [kb.list_runs(c, t)[0].outcome for t in tids] == ["timed_out"] * 2


@pytest.mark.parametrize("mode", ["shadow", "on"])
def test_the_closeout_lists_a_board_whose_rows_cannot_be_read(board, mode):
    c, home = board
    tid = card(c, metadata={"pr_url": str(OWN)})
    c.execute("UPDATE tasks SET session_id='s1' WHERE id=?", (tid,))
    kb.create_board("other")
    with kb.connect_closing(board="other") as other:
        second = kb.create_task(other, title="second", board="other")
        other.execute("UPDATE tasks SET session_id='s1' WHERE id=?", (second,))
        other.commit()
    c.execute("DROP TABLE card_prs")
    c.commit()
    boards.switch(home, prs=mode)
    cards, unreadable = session.load_cards(home, ["s1"])
    assert ({x["id"] for x in cards}, unreadable) == (
        ({second}, ["default"]) if mode == "on" else ({tid, second}, []))
    assert session.build(home, ["s1"], network=False)["unreadable_boards"] == unreadable


# --- the respawn guard, the survivor gate, the timeout walk ---------------------------------------------

def _sent_back(c, tid, now):
    kb.add_comment(c, tid, "worker", "https://github.com/ANG-Ventures/hermes-agent/pull/22")
    c.execute("UPDATE task_comments SET created_at=? WHERE task_id=?", (now - 300, tid))
    c.execute("UPDATE tasks SET status='ready', claim_lock=NULL, claim_expires=NULL, current_run_id=NULL WHERE id=?", (tid,))


@pytest.mark.parametrize("mode", ["off", "on"])
@pytest.mark.parametrize("linked_ago", [400, 100])
def test_a_link_recorded_after_a_send_back_does_not_hide_it(board, monkeypatch, mode, linked_ago):
    c, home = board
    tid, now = card(c, (OWN, "implements", "opened")), int(time.time())
    _sent_back(c, tid, now)
    kb._append_event(c, tid, "changes_requested", {})
    c.execute("UPDATE task_events SET created_at=? WHERE task_id=? AND kind='changes_requested'", (now - 200, tid))
    c.execute("UPDATE card_prs SET created_at=?", (now - linked_ago,))
    c.commit()
    monkeypatch.setitem(kb._PR_HEAD_REF_CACHE, (REPO, 22), f"w/{tid}")
    boards.switch(home, prs=mode)
    assert dispatch.check_respawn_guard(c, tid, pr_state_resolver=OPEN) is None


@pytest.mark.parametrize("sent_back_ago,run_ago,answer", [
    (200, 150, "active_pr"),   # the run after the send-back opened the PR
    (200, 300, None),          # linked late: nobody has worked the send-back
    (50, 150, None)])          # sent back after the PR was linked
def test_a_pr_known_only_by_its_row_is_dated_by_the_run_that_led_to_it(board, sent_back_ago, run_ago, answer):
    c, _ = board
    tid, now = card(c, (OWN, "implements", "opened")), int(time.time())
    c.execute("UPDATE tasks SET status='ready', claim_lock=NULL, claim_expires=NULL, current_run_id=NULL WHERE id=?", (tid,))
    for ago, kind in sorted([(sent_back_ago, "changes_requested"), (run_ago, "spawned")], reverse=True):
        kb._append_event(c, tid, kind, {})
        c.execute("UPDATE task_events SET created_at=? WHERE id=last_insert_rowid()", (now - ago,))
    c.execute("UPDATE task_runs SET started_at=?", (now - run_ago,))
    c.execute("UPDATE card_prs SET created_at=?", (now - 100,))
    c.commit()
    assert dispatch.check_respawn_guard(c, tid, pr_state_resolver=OPEN) == answer


def test_a_link_that_names_its_run_is_dated_by_that_run(board):
    c, _ = board
    tid, now = card(c, (OWN, "implements", "handback")), int(time.time())
    c.execute("UPDATE tasks SET status='ready', claim_lock=NULL, claim_expires=NULL, current_run_id=NULL WHERE id=?", (tid,))
    opened = c.execute("SELECT id FROM task_runs").fetchone()[0]
    c.execute("UPDATE task_runs SET started_at=?", (now - 300,))
    c.execute("INSERT INTO task_runs(task_id,profile,status,started_at,ended_at) VALUES(?,'worker','failed',?,?)",
              (tid, now - 150, now - 149))   # after the send-back, and it did nothing
    for ago, kind in ((200, "changes_requested"), (150, "spawned")):
        kb._append_event(c, tid, kind, {})
        c.execute("UPDATE task_events SET created_at=? WHERE id=last_insert_rowid()", (now - ago,))
    c.execute("UPDATE card_prs SET created_at=?", (now - 100,))
    c.commit()
    assert dispatch.check_respawn_guard(c, tid, pr_state_resolver=OPEN) == "active_pr"
    c.execute("UPDATE card_prs SET run_id=?", (opened,))
    c.commit()
    assert dispatch.check_respawn_guard(c, tid, pr_state_resolver=OPEN) is None


def test_the_guard_keeps_the_spelling_and_its_readers_fold_it(board, monkeypatch):
    from gateway.kanban_watchers import _GuardStuckNotifier
    from hermes_cli import kanban_held_pr_wake as held
    c, home = board
    tid = card(c, (OWN, "implements", "handback"))
    _sent_back(c, tid, int(time.time()))
    c.commit()
    monkeypatch.setitem(kb._PR_HEAD_REF_CACHE, (REPO, 22), f"w/{tid}")
    said = {}
    for mode in ("off", "on"):
        boards.switch(home, prs=mode)
        said[mode] = detail = {}
        assert dispatch.check_respawn_guard(c, tid, pr_state_resolver=OPEN, detail=detail) == "active_pr"
    assert said["on"] == said["off"] and "ANG-Ventures" in said["on"]["pr"]
    c.execute("DELETE FROM task_comments")   # out of the guard's window: only the row names the PR now
    lower: dict = {}
    dispatch.check_respawn_guard(c, tid, pr_state_resolver=OPEN, detail=lower)
    assert lower["pr"] == said["on"]["pr"].lower()
    for i, pr in enumerate((said["on"]["pr"], lower["pr"])):
        kb._append_event(c, tid, "respawn_guarded", {"reason": "active_pr", "pr": pr, "hold": kb.RESPAWN_GUARD_HOLD_LABELLED})
        c.execute("UPDATE task_events SET created_at=? WHERE id=last_insert_rowid()", (1000 + i,))
    assert held._held_since(c, tid, lower["pr"]) == 1000
    kb._append_event(c, tid, held.WAKE_EVENT, {"source": held.WAKE_SOURCE, "pr": said["on"]["pr"]})
    assert held._already_woke(c, tid, lower["pr"])
    ledger = home / "pages.json"
    ledger.write_text(json.dumps({f"default|{tid}|active_pr|pr={said['on']['pr']}": 5.0}))
    item = {"task_id": tid, "reason": "active_pr", "pr": lower["pr"], "guarded_since": 1}
    assert _GuardStuckNotifier(ledger).observe([("default", item)], lambda *_: pytest.fail("paged twice")) == 0


def test_an_open_successor_blocks_an_unrelated_survivor(board):
    c, _ = board
    tid = park(c)
    with pytest.raises(op.RoutedPrOpenError):
        kb._enforce_routed_pr_survivor(c, tid, survivor_pr=f"{REPO}#33", survivor_ref=None, abandon_routed_pr=None,
                                       query_fn=lambda _, n: {"state": "MERGED" if n == 33 else "OPEN"})


@pytest.mark.parametrize("source,found", [("stamp", True), ("verb", False)])
def test_only_a_correction_hides_the_pushed_branch_of_a_timed_out_run(board, monkeypatch, source, found):
    c, _ = board
    tid = card(c, (PrRef(REPO, 44), "works_on", source), completion_contract=REPO)
    monkeypatch.setattr(dispatch, "_gh_json", lambda _: [{"number": 44, "head": {"ref": f"wt/{tid}", "sha": "pushed"}}])
    monkeypatch.setattr(dispatch, "_pushed_during_run", lambda *_: True)
    got = dispatch.timed_out_handback_pr(c, tid, 123)
    assert (got and got["pr"]) == (f"{REPO}#44" if found else None)


# --- the cost with every switch off -----------------------------------------------------------------------

def test_the_proof_of_a_comment_is_looked_up_once(board, monkeypatch):
    from hermes_cli import kanban_actors as actors
    c, home = board
    boards.switch(home, prs="off")
    tid = kb.create_task(c, title="card")
    asked = []
    monkeypatch.setattr(actors, "_proof", lambda *a: asked.append(a) or "none")
    monkeypatch.setenv("HERMES_KANBAN_JOURNAL", "off")
    kb.add_comment(c, tid, "apollo", "hello")
    assert len(asked) == 1     # the stamp, in every mode
    monkeypatch.setenv("HERMES_KANBAN_JOURNAL", "1")
    kb.add_comment(c, tid, "apollo", "again")
    assert len(asked) == 2     # the journal takes it from the stamp
