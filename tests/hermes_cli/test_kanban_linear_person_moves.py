"""t_4ddd96ba: a listed person's status move in Linear is the same move on the dashboard, or is answered and undone.

Offline: Linear is the recorded GraphQL fake; synthetic boards and text under ``tmp_path``."""
from __future__ import annotations

import contextlib
import json
import sys
import time

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_linear_moves as moves
from hermes_cli import kanban_linear_out as lo
from hermes_cli import kanban_linear_transport as lt
from hermes_cli.kanban_workflow import ARCHIVED, DEFAULT_WORKFLOW
from tests.hermes_cli.test_kanban_linear_b2 import _id, _linear_home
from tests.hermes_cli.test_kanban_linear_native_intake import NATIVE, _candidate, _native
from tests.hermes_cli.test_kanban_linear_status_request import _sync
from tests.hermes_cli.test_kanban_linear_transport import ME, PERSON, FakeLinear, _rid
from tests.hermes_cli.test_kanban_linear_w5 import cli

pytestmark = [pytest.mark.skipif(sys.platform == "win32", reason="fcntl board sync lock"),
              pytest.mark.usefixtures("all_assignees_spawnable")]
ACTOR = f"linear:{PERSON}"
REAL_TEXT = 'real_text: {approved_ref: "12345678901234567"}'   # without it the send filter keeps every answer local
PAIRS = sorted({(src, dst) for src, dsts in DEFAULT_WORKFLOW.manual.items() for dst in dsts}
               | {(src, ARCHIVED) for src in DEFAULT_WORKFLOW.keys()})


def _config(line: str) -> None:
    cfg = kb.kanban_home() / "config.yaml"
    cfg.write_text(cfg.read_text(encoding="utf-8") + f"        {line}\n", encoding="utf-8")


def _put(card: str, status: str) -> None:
    """The local status, by the verbs a card takes; the raw write only where no verb leads there from ready."""
    with contextlib.closing(kb.connect()) as conn:
        if status == "blocked":
            assert kb.block_task(conn, card, reason="synthetic", kind="needs_input")
        elif status == "review":
            assert kb.request_review(conn, card, summary="synthetic", reviewer="human", force=True)
        elif status == "done":
            assert kb.complete_task(conn, card, summary="synthetic", force=True)
        elif status == ARCHIVED:
            assert kb.archive_task(conn, card)
        elif status == "scheduled":
            assert kb.schedule_task(conn, card, reason="synthetic", wake_at=int(time.time()) + 86400)
        elif status == "running":
            assert kb.claim_task(conn, card)
        elif status != "ready":
            with kb.write_txn(conn):
                conn.execute("UPDATE tasks SET status = ? WHERE id = ?", (status, card))


def _board(tmp_path, monkeypatch, status="ready", movers=(PERSON,)):
    """``(fake, card, issue id)``: one card confirmed in Linear at ``status``."""
    fake = FakeLinear()
    _linear_home(tmp_path, monkeypatch, fake)
    _config(REAL_TEXT)
    if movers is not None:
        _config(f"person_moves: {json.dumps(list(movers))}")
    card = _id(cli("create", "alpha card", "--assignee", "lane-a", "--json"))
    assert _sync()["exit"] == 0
    if status != "ready":
        _put(card, status)
        assert _sync()["exit"] == 0
    with contextlib.closing(kb.connect()) as conn:
        iid = _rid(conn, "card", card)
        assert (kb.get_task(conn, card).status, lo.card_state(conn, card)) == (status, lo.CONFIRMED)
    assert fake.issues[iid]["state"] == f"state-{status}"
    return fake, card, iid


def _posting(transport, post):
    transport.post = post
    return transport


def _look(card: str) -> dict:
    with contextlib.closing(kb.connect()) as conn:
        return {"status": kb.get_task(conn, card).status, "out": lo.card_state(conn, card),
                "hold": lo.status_hold(conn, card),
                "answers": [c.body for c in kb.list_comments(conn, card) if c.author == moves.AUTHOR],
                "runs": conn.execute("SELECT COUNT(*) FROM task_runs WHERE task_id = ? AND outcome IS NULL",
                                     (card,)).fetchone()[0],
                "events": conn.execute("SELECT kind, actor_profile FROM task_events WHERE task_id = ? ORDER BY id",
                                       (card,)).fetchall()}


def _assert_undone(fake, card, iid, status, why, step) -> None:
    """Linear is back on ``status``, one answer is in both places, no hold, and a further sync adds nothing."""
    assert step["exit"] == 0, step
    got = _look(card)
    assert (got["status"], got["out"], got["hold"]) == (status, lo.CONFIRMED, "")
    assert len(got["answers"]) == 1 and why in got["answers"][0], got["answers"]
    assert fake.issues[iid]["state"] == f"state-{status}"
    assert len([c for c in fake.comments.values() if why in c["body"]]) == 1
    since = len(fake.requests)
    assert _sync()["exit"] == 0
    assert not {"IssueUpdate", "CommentCreate", "AttachmentCreate"} & set(fake.ops()[since:])
    assert _look(card) == got


# --- applied ----------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("src,dst", [p for p in PAIRS if p[0] != "running"])
def test_every_manual_move_runs_the_dashboards_verb_as_the_person(tmp_path, monkeypatch, src, dst):
    fake, card, iid = _board(tmp_path, monkeypatch, src)
    before = _look(card)
    fake.person_edit(iid, state=f"state-{dst}")
    step = _sync()
    assert step["exit"] == 0 and f"applied as {ACTOR}" in step["stdout"], step
    got = _look(card)
    assert (got["status"], got["out"], got["hold"], got["answers"]) == (dst, lo.CONFIRMED, "", [])
    assert fake.issues[iid]["state"] == f"state-{dst}" and got["runs"] == before["runs"]
    kind = {"done": "completed", "review": "review_requested", "blocked": "blocked", ARCHIVED: "archived",
            "ready": "unblocked" if src in ("blocked", "scheduled") else "status"}.get(dst, "status")
    assert (kind, ACTOR) in [tuple(e) for e in got["events"][len(before["events"]):]], got["events"]
    if dst in ("done", "review"):
        with contextlib.closing(kb.connect()) as conn:
            assert kb.latest_run(conn, card).summary == f"Moved to {dst.capitalize()} in Linear by {ACTOR}"
    since = len(fake.requests)
    assert _sync()["exit"] == 0 and _look(card) == got
    assert "IssueUpdate" not in fake.ops()[since:]


def test_a_parent_moved_to_done_releases_its_child_by_the_normal_rule(tmp_path, monkeypatch):
    fake, parent, piid = _board(tmp_path, monkeypatch)
    child = _id(cli("create", "bravo card", "--assignee", "lane-a", "--parent", parent, "--json"))
    assert _sync()["exit"] == 0 and _look(child)["status"] == "todo"
    fake.person_edit(piid, state="state-done")
    assert cli("claim", child)["exit"] != 0          # nothing has read the move yet
    assert _sync()["exit"] == 0
    assert (_look(parent)["status"], _look(child)["status"]) == ("done", "ready")
    assert _look(parent)["runs"] == _look(child)["runs"] == 0


def test_the_released_child_is_not_claimed_until_the_parent_is_confirmed(tmp_path, monkeypatch):
    fake, parent, piid = _board(tmp_path, monkeypatch)
    child = _id(cli("create", "bravo card", "--assignee", "lane-a", "--parent", parent, "--json"))
    assert _sync()["exit"] == 0
    fake.person_edit(piid, state="state-done")
    real = fake.post

    def no_writes(url, body, headers, timeout):
        if b"mutation" in body:
            raise TimeoutError("synthetic: no write arrives")
        return real(url, body, headers, timeout)
    build = lt.build
    with monkeypatch.context() as down:
        down.setattr(lt, "build", lambda e, **kw: _posting(build(e, **kw), no_writes))
        _sync()
        assert _look(parent)["status"] == "done" and _look(parent)["out"] != lo.CONFIRMED
        assert cli("claim", child)["exit"] != 0 and _look(child)["runs"] == 0
    assert _sync()["exit"] == 0 and _look(parent)["out"] == lo.CONFIRMED
    assert cli("claim", child)["exit"] == 0


# --- refused ----------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("src,dst", [("ready", "running"), *[p for p in PAIRS if p[0] == "running"]])
def test_no_move_to_or_from_running_is_applied(tmp_path, monkeypatch, src, dst):
    fake, card, iid = _board(tmp_path, monkeypatch, src)
    runs = _look(card)["runs"]
    fake.person_edit(iid, state=f"state-{dst}")
    _assert_undone(fake, card, iid, src, moves.RUNNING, _sync())
    assert _look(card)["runs"] == runs


@pytest.mark.parametrize("who,bot", [(ME, None), (PERSON, "bot-synthetic"), ("user-stranger", None), (None, None)])
def test_only_a_listed_persons_own_move_runs_a_verb(tmp_path, monkeypatch, who, bot):
    fake, card, iid = _board(tmp_path, monkeypatch, movers=(PERSON, ME))   # the app itself does not count, even listed
    events = len(_look(card)["events"])
    fake.person_edit(iid, state="state-done", who=who, bot=bot)
    _assert_undone(fake, card, iid, "ready", moves.NOT_LISTED, _sync())
    assert {k for k, _ in _look(card)["events"][events:]} == {"commented"}


def test_an_empty_list_answers_every_move(tmp_path, monkeypatch):
    fake, card, iid = _board(tmp_path, monkeypatch, movers=())
    fake.person_edit(iid, state="state-done")
    _assert_undone(fake, card, iid, "ready", moves.NOT_LISTED, _sync())


@pytest.mark.parametrize("src,state,why", [("ready", "scheduled", moves.NOT_A_MOVE), ("review", "ready", moves.NOT_A_MOVE),
                                           ("ready", "backlog", moves.NOT_A_MOVE)])
def test_a_move_the_board_does_not_have_is_undone(tmp_path, monkeypatch, src, state, why):
    fake, card, iid = _board(tmp_path, monkeypatch, src)
    fake.person_edit(iid, state=f"state-{state}")
    _assert_undone(fake, card, iid, src, why, _sync())


def test_a_local_status_that_moved_meanwhile_wins_and_pending_comments_go_out(tmp_path, monkeypatch):
    fake, card, iid = _board(tmp_path, monkeypatch)
    _config("send: deferred")
    fake.person_edit(iid, state="state-done")
    _put(card, "blocked")
    with contextlib.closing(kb.connect()) as conn:
        kb.add_comment(conn, card, "lane-a", "synthetic pending note")
    _assert_undone(fake, card, iid, "blocked", moves.MOVED_MEANWHILE, _sync())
    assert any("synthetic pending note" in c["body"] for c in fake.comments.values())


@pytest.mark.parametrize("dst", ["ready", "done", "review"])
def test_a_verb_that_refuses_names_the_open_parent_and_nothing_else(tmp_path, monkeypatch, dst):
    fake, parent, _ = _board(tmp_path, monkeypatch)
    child = _id(cli("create", "bravo card", "--assignee", "lane-a", "--parent", parent, "--json"))
    assert _sync()["exit"] == 0
    with contextlib.closing(kb.connect()) as conn:
        iid = _rid(conn, "card", child)
    src = "todo"
    if dst != "ready":
        src = "blocked" if dst == "done" else "todo"
        if src == "blocked":
            with contextlib.closing(kb.connect()) as conn, kb.write_txn(conn):
                conn.execute("UPDATE tasks SET status = 'blocked' WHERE id = ?", (child,))
            assert _sync()["exit"] == 0
    fake.person_edit(iid, state=f"state-{dst}")
    why = moves.NOT_A_MOVE if (src, dst) == ("todo", "review") else f"It waits on {parent}."
    _assert_undone(fake, child, iid, src, why, _sync())


@pytest.mark.parametrize("lands", ["review", "todo"])
def test_an_unblock_that_lands_elsewhere_is_not_called_refused(tmp_path, monkeypatch, lands):
    fake, card, iid = _board(tmp_path, monkeypatch, "review" if lands == "review" else "ready")
    if lands == "todo":
        parent = _id(cli("create", "bravo card", "--assignee", "lane-a", "--json"))
        with contextlib.closing(kb.connect()) as conn, kb.write_txn(conn):
            conn.execute("INSERT INTO task_links (parent_id, child_id) VALUES (?, ?)", (parent, card))
    _put(card, "blocked")
    assert _sync()["exit"] == 0
    fake.person_edit(iid, state="state-ready")
    step = _sync()
    assert f"applied as {ACTOR}; the board's rules put the card in {lands.capitalize()}" in step["stdout"], step
    _assert_undone(fake, card, iid, lands, f"was applied, and the board's rules put the card in {lands.capitalize()}",
                   step)
    assert ("unblocked", ACTOR) in [tuple(e) for e in _look(card)["events"]]


def test_a_verb_that_raises_is_answered_without_its_text(tmp_path, monkeypatch):
    fake, card, iid = _board(tmp_path, monkeypatch)

    def boom(*_a, **_k):
        raise RuntimeError("private detail")
    monkeypatch.setattr(kb, "block_task", boom)
    fake.person_edit(iid, state="state-blocked")
    step = _sync()
    assert "(RuntimeError)" in step["stdout"] and "private detail" not in step["stdout"] + fake.sent_text()
    _assert_undone(fake, card, iid, "ready", moves.RULES, step)


def test_duplicate_is_answered_once_and_the_hold_stays(tmp_path, monkeypatch):
    from tests.hermes_cli import linear_fake
    monkeypatch.setattr(linear_fake, "STATES", (*linear_fake.STATES, "Duplicate"))
    fake, card, iid = _board(tmp_path, monkeypatch)
    with contextlib.closing(kb.connect()) as conn, kb.write_txn(conn):   # a split write whose record did not land
        conn.execute(lo.ISSUE_ACK_SCHEMA)
        conn.execute("INSERT INTO kanban_linear_out_issue_ack (linear_id, title_hash, body_hash, status, priority, written) "
                     "VALUES (?, '', '', 'Ready', 0, 'stateId')", (iid,))
    fake.person_edit(iid, state="state-duplicate")
    for _ in range(3):
        step = _sync()
        assert step["exit"] == 3 and "status_request local=ready linear=Duplicate" in step["stdout"], step
    got = _look(card)
    assert len(got["answers"]) == 1 and got["hold"] and fake.issues[iid]["state"] == "state-duplicate"
    with contextlib.closing(kb.connect()) as conn, kb.write_txn(conn):
        assert lo.issue_ack(conn, iid)[2] == "Ready"   # "Duplicate" there would read as our own write
        conn.execute("DELETE FROM kanban_linear_out_issue_ack")
    fake.person_edit(iid, state="state-ready")
    assert _sync()["exit"] == 0
    assert _look(card)["hold"] == "" and len([c for c in fake.comments.values() if "Duplicate" in c["body"]]) == 1


def test_a_second_move_after_an_answer_is_judged_again(tmp_path, monkeypatch):
    fake, card, iid = _board(tmp_path, monkeypatch)
    fake.person_edit(iid, state="state-running")
    assert _sync()["exit"] == 0 and fake.issues[iid]["state"] == "state-ready"
    fake.person_edit(iid, state="state-running")
    assert _sync()["exit"] == 0 and len(_look(card)["answers"]) == 2
    fake.person_edit(iid, state="state-blocked")
    assert _sync()["exit"] == 0 and _look(card)["status"] == "blocked"


# --- the history entry is late ------------------------------------------------------------------------------------------

def test_a_late_history_entry_holds_the_move_and_then_applies_it(tmp_path, monkeypatch):
    fake, card, iid = _board(tmp_path, monkeypatch)
    fake.person_edit(iid, state="state-blocked")
    fake.late_moves = moves.LOOKS - 1
    for look in range(1, moves.LOOKS):
        step = _sync()
        assert step["exit"] == 3 and f"run {look} of {moves.LOOKS}" in step["stdout"], step
        assert _look(card)["answers"] == [] and fake.issues[iid]["state"] == "state-blocked"
    assert _sync()["exit"] == 0 and _look(card)["status"] == "blocked"


def test_a_move_nobody_can_be_named_for_is_undone_after_five_runs(tmp_path, monkeypatch):
    fake, card, iid = _board(tmp_path, monkeypatch)
    fake.person_edit(iid, state="state-blocked")
    fake.late_moves = 99
    for _ in range(moves.LOOKS - 1):
        assert _sync()["exit"] == 3
    assert f"would be refused: {moves.UNSEEN}" in cli("linear-sync", "--dry-run")["stdout"]
    _assert_undone(fake, card, iid, "ready", moves.UNSEEN, _sync())


# --- a run that dies ----------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("dst,where", [("blocked", "_save"), ("running", "reconcile_status_requests")])
def test_a_run_killed_half_way_is_finished_by_the_next(tmp_path, monkeypatch, dst, where):
    fake, card, iid = _board(tmp_path, monkeypatch)
    fake.person_edit(iid, state=f"state-{dst}")

    class Killed(BaseException):
        pass

    def die(*_a, **_k):
        raise Killed
    with monkeypatch.context() as crash:
        if where == "_save":     # after the verb, before anything is recorded or the hold is cleared
            crash.setattr(moves, "_save", die)
        else:                    # after the answer is committed, before the flush
            crash.setattr(moves, "reconcile_status_requests", die)
        with pytest.raises(Killed):
            _sync()
    if dst == "blocked":
        assert _look(card)["status"] == "blocked" and _look(card)["hold"]
        assert _sync()["exit"] == 0
        got = _look(card)
        assert (got["status"], got["hold"], got["answers"], got["out"]) == ("blocked", "", [], lo.CONFIRMED)
        assert [k for k, _ in got["events"]].count("blocked") == 1
    else:
        assert len(_look(card)["answers"]) == 1 and fake.issues[iid]["state"] == "state-running"
        _assert_undone(fake, card, iid, "ready", moves.RUNNING, _sync())


@pytest.mark.parametrize("who", [PERSON, "user-stranger"])
def test_an_unsent_answer_does_not_write_over_a_newer_move_to_the_same_state(tmp_path, monkeypatch, who):
    fake, card, iid = _board(tmp_path, monkeypatch)
    fake.person_edit(iid, state="state-blocked", who="user-stranger")

    class Killed(BaseException):
        pass

    def die(*_a, **_k):
        raise Killed
    with monkeypatch.context() as crash:
        crash.setattr(moves, "reconcile_status_requests", die)
        with pytest.raises(Killed):
            _sync()
    assert len(_look(card)["answers"]) == 1
    fake.person_edit(iid, state="state-ready", who=who)
    fake.person_edit(iid, state="state-blocked", who=who)
    dry = cli("linear-sync", "--dry-run")["stdout"]
    assert ("would be applied" if who == PERSON else "would be refused") in dry and len(_look(card)["answers"]) == 1
    assert _sync()["exit"] == 0
    got = _look(card)
    status, answers = ("blocked", 1) if who == PERSON else ("ready", 2)
    assert (got["status"], got["hold"], got["out"], len(got["answers"])) == (status, "", lo.CONFIRMED, answers)
    assert fake.issues[iid]["state"] == f"state-{status}"


# --- the key, the cost, a native issue, a dry run -------------------------------------------------------------------------

@pytest.mark.parametrize("value", ["user-person", "[1]", "['bad id']", "{}", ""])
def test_a_malformed_list_refuses_the_sync(tmp_path, monkeypatch, value):
    fake, card, iid = _board(tmp_path, monkeypatch, movers=None)
    _config(f"person_moves: {value}")
    fake.person_edit(iid, state="state-done")
    since = len(fake.http)
    step = _sync()
    assert step["exit"] == 2 and "person_moves must be a list" in step["stderr"], step
    assert "Issues" not in fake.http[since:] and _look(card)["status"] == "ready"


def test_a_board_whose_answers_could_not_be_sent_refuses_the_key(tmp_path, monkeypatch):
    fake = FakeLinear()
    _linear_home(tmp_path, monkeypatch, fake)
    _config(f"person_moves: [{PERSON}]")
    step = _sync()
    assert step["exit"] == 2 and "person_moves requires an approved real_text" in step["stderr"], step


def test_without_the_key_the_move_is_held_and_its_history_never_read(tmp_path, monkeypatch):
    fake, card, iid = _board(tmp_path, monkeypatch, movers=None)
    fake.person_edit(iid, state="state-done")
    step = _sync()
    assert step["exit"] == 3 and f"{card}: status_request local=ready linear=Done" in step["stdout"], step
    assert "StatusMoves" not in fake.ops() and _look(card)["answers"] == []


def test_an_idle_run_costs_two_requests(tmp_path, monkeypatch):
    fake, _, _ = _board(tmp_path, monkeypatch)
    assert _sync()["exit"] == 0
    since = len(fake.http)
    assert _sync()["exit"] == 0
    assert len(fake.http) - since == 2, fake.http[since:]


@pytest.mark.parametrize("taken_in,dst", [("todo", "ready"), ("todo", "running"), ("running", "ready")])
def test_a_later_move_of_an_issue_created_in_linear_counts(tmp_path, monkeypatch, taken_in, dst):
    fake = FakeLinear()
    _linear_home(tmp_path, monkeypatch, fake)
    _config(REAL_TEXT)
    _config(f"intake_creators: [{PERSON}]")
    _config("intake_scope: dedicated-team")
    _config(f"person_moves: [{PERSON}]")
    _native(fake)
    fake.issues[NATIVE]["state"] = f"state-{taken_in}"
    assert _sync()["exit"] == 0
    with contextlib.closing(kb.connect()) as conn:
        card = _candidate(conn)
    assert _look(card)["status"] == "triage"
    fake.person_edit(NATIVE, state=f"state-{dst}")
    step = _sync()
    if "running" in (taken_in, dst):
        _assert_undone(fake, card, NATIVE, "triage", moves.RUNNING, step)
    else:
        assert step["exit"] == 0 and _look(card)["status"] == "ready" and _look(card)["out"] == lo.CONFIRMED
        assert fake.issues[NATIVE]["state"] == "state-ready"


def test_a_dry_run_says_what_it_would_do_and_does_nothing(tmp_path, monkeypatch):
    fake, card, iid = _board(tmp_path, monkeypatch)
    fake.person_edit(iid, state="state-done")
    before, since = _look(card), len(fake.requests)
    step = cli("linear-sync", "--dry-run")
    assert f"would be applied as {ACTOR}" in step["stdout"], step
    assert _look(card) == before and not {"IssueUpdate", "CommentCreate"} & set(fake.ops()[since:])
