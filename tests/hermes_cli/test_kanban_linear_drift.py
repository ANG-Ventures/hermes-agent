"""Somebody deleted, trashed, archived or moved an issue of ours, or deleted a comment of ours (t_45676716).

Offline: the real ``linear-sync``, ``claim`` and ``linear-sync --rebuild`` verbs against the recorded fake. The first tests
are the probes wb_comment, wb_issue and p4 of t_364b1e49, which found that the sync stayed green after each.
"""
from __future__ import annotations

import contextlib
import json
import sqlite3
import sys

import pytest

from hermes_cli import kanban_db as kb, kanban_linear_drift as drift, kanban_linear_out as lo
from hermes_cli import kanban_linear_transport as lt
from tests.hermes_cli.linear_fake import ME, NS, ORG, OTHER_TEAM, PERSON, TEAM, RecoveryLinear
from tests.hermes_cli.test_kanban_linear_native_intake import NATIVE, _board as _intake_board, _candidate, _native
from tests.hermes_cli.test_kanban_linear_transport import _rid
from tests.hermes_cli.test_kanban_linear_w5 import _inject, cli

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="fcntl board sync lock")


SWITCH = "        drift_check: true\n"


class Board:
    """An enrolled board with a parent, its child and two more cards, each with a comment, all of it in Linear."""

    def __init__(self, tmp_path, monkeypatch, *, extra: str = "", checkpoint: bool = True, on: bool = True) -> None:
        self.fake, home = RecoveryLinear(), tmp_path / "home"
        (home / "secrets" / "op-cache").mkdir(parents=True)
        (home / "config").mkdir()
        (home / "config" / "secret-classes.json").write_text("{}", encoding="utf-8")
        monkeypatch.setenv("HERMES_HOME", str(home))
        for var in ("HERMES_KANBAN_DB", "HERMES_KANBAN_HOME", "HERMES_KANBAN_BOARD", "HERMES_KANBAN_WORKSPACES_ROOT"):
            monkeypatch.delenv(var, raising=False)
        (home / "config.yaml").write_text(
            "kanban:\n  backend:\n    boards:\n      default: linear\n  linear:\n    boards:\n      default:\n"
            f"        namespace: {NS}\n        team_id: {TEAM}\n        workspace_id: {ORG}\n"
            "        real_text: {approved_ref: \"1583258346365124713\"}\n        send: deferred\n"
            + "        recovery_checkpoint: true\n" * checkpoint + SWITCH * on + extra, encoding="utf-8")
        _inject(monkeypatch, self.fake)
        kb.init_db()
        with self.open() as conn:
            self.parent = kb.create_task(conn, title="parent card", body="text", assignee="lane-a")
            self.card = kb.create_task(conn, title="live card", body="text", assignee="lane-a", parents=[self.parent])
            self.others = [kb.create_task(conn, title=f"card {n}", body="text", assignee="lane-a") for n in range(2)]
            self.cards = [self.parent, self.card, *self.others]
            for card in self.cards:
                kb.add_comment(conn, card, "lane-a", f"a note on {card}")
        assert self.sync()["exit"] == 0

    @staticmethod
    def open():
        return contextlib.closing(kb.connect())

    @staticmethod
    def sync(*argv: str) -> dict:
        lt._MEMO.clear()   # each run is a process of its own
        return cli("linear-sync", *argv)

    def issue(self, card: str) -> dict:
        with self.open() as conn:
            return self.fake.issues[_rid(conn, "card", card)]

    def comment(self, card: str) -> str:
        iid = self.issue(card)["id"]
        return next(cid for cid, c in self.fake.comments.items() if c["issue"] == iid and c["user"] == ME)

    def status(self, card: str, status: str) -> None:
        with self.open() as conn, kb.write_txn(conn):
            conn.execute("UPDATE tasks SET status = ? WHERE id = ?", (status, card))

    def ops(self, since: int) -> list:
        return self.fake.http[since:]

    def rebuild(self) -> dict:
        """The cold rebuild: the board's file is gone, only its checkpoint is left."""
        db = kb.kanban_db_path()
        for path in db.parent.glob(db.name + "*"):
            if "checkpoint" not in path.name:
                path.unlink()
        return self.sync("--rebuild")


@pytest.fixture
def board(tmp_path, monkeypatch, all_assignees_spawnable):
    return Board(tmp_path, monkeypatch)


def _lines(step: dict) -> list:
    return [ln for ln in step["stdout"].splitlines() if ln.startswith(("pending ", "conflict "))]


def _delete_comment(b: Board) -> None:
    del b.fake.comments[b.comment(b.card)]


def _delete_issue(b: Board) -> None:
    b.fake.purge(b.issue(b.card)["id"])


def _delete_parent(b: Board) -> None:
    b.fake.purge(b.issue(b.parent)["id"])


def _archive(b: Board) -> None:
    assert b.fake._IssueArchive({"id": b.issue(b.card)["id"]})[1] is None


def _move(b: Board) -> None:
    b.fake.person_edit(b.issue(b.card)["id"], team=OTHER_TEAM, state="state-elsewhere")


REPAIRED = [(_delete_comment, "card", drift.COMMENT_DELETED), (_delete_issue, "card", drift.DELETED),
            (_delete_parent, "parent", drift.DELETED), (_archive, "card", drift.ARCHIVED), (_move, "card", drift.MOVED)]


@pytest.mark.parametrize("as_of", [False, True])
@pytest.mark.parametrize("change, name, code", REPAIRED)
def test_the_next_sync_says_it_repairs_it_and_the_board_can_be_rebuilt(
        tmp_path, monkeypatch, all_assignees_spawnable, change, name, code, as_of):
    board = Board(tmp_path, monkeypatch, extra="        checkpoint_as_of: true\n" * as_of)
    card, before = getattr(board, name), set(board.fake.issues)
    comments = set(board.fake.comments)
    change(board)
    step = board.sync()
    assert step["exit"] == 3 and _lines(step) == [f"pending {card}: {code}"], step
    assert "checkpoint: confirmed" in step["stdout"]
    assert set(board.fake.issues) == before and set(board.fake.comments) == comments   # the same ids, nothing twice
    issue = board.issue(card)
    assert issue["team"] == TEAM and not issue.get("archivedAt") and issue["creator"] == ME
    step = board.sync()   # said once: the next run is as quiet as before
    assert step["exit"] == 0 and not _lines(step), step
    with board.open() as conn:
        assert drift.hold(conn, card) is None and lo.card_state(conn, card) == lo.CONFIRMED
    assert cli("claim", board.parent)["exit"] == 0
    assert board.sync()["exit"] == 0   # the claim itself is a change the checkpoint waits for
    step = board.rebuild()
    assert step["exit"] == 0 and "staged=4 comments=4 active_links=1" in step["stdout"], step
    assert f"completeness={'partial-as-of' if as_of else 'matched-to'}-checkpoint" in step["stdout"]
    assert not as_of or "No card had a change that Linear had not confirmed" in step["stdout"]


def test_a_trashed_issue_holds_its_card_by_name_and_is_not_made_again(board):
    iid = board.issue(board.card)["id"]
    assert board.fake._IssueArchive({"id": iid, "trash": True})[1] is None
    before, n = json.dumps(board.fake.issues[iid], sort_keys=True), len(board.fake.http)
    for _ in range(2):   # said on every run until a person decides
        step = board.sync()
        assert step["exit"] == 3 and _lines(step) == [f"conflict {board.card}: {drift.TRASHED}"], step
        assert f"drift: {board.card}: {drift.SENTENCES[drift.TRASHED]}" in step["stdout"]
    with board.open() as conn:
        kb.add_comment(conn, board.card, "lane-a", "a later note")
        assert drift.hold(conn, board.card) == (drift.TRASHED, drift.SENTENCES[drift.TRASHED])
        assert lo.card_state(conn, board.card) == lo.CONFLICT
    step = board.sync()
    assert step["exit"] == 3 and _lines(step) == [f"conflict {board.card}: {drift.TRASHED}"]
    assert not {"WriteBatch", "IssueCreate", "IssueUpdate", "IssueUnarchive"} & set(board.ops(n))
    assert json.dumps(board.fake.issues[iid], sort_keys=True) == before and len(board.fake.issues) == 4
    assert board.fake._IssueUnarchive({"id": iid})[1] is None   # a person restores it
    step = board.sync()
    assert step["exit"] == 0, step
    assert "a later note" in [c["body"] for c in board.fake.comments.values()]


def test_show_and_list_print_the_hold_until_the_issue_is_back(board):
    said = f"{drift.TRASHED}: {drift.SENTENCES[drift.TRASHED]}"
    iid = board.issue(board.card)["id"]
    assert board.fake._IssueArchive({"id": iid, "trash": True})[1] is None
    board.sync()
    assert said in cli("show", board.card)["stdout"]
    assert [ln.split()[1] for ln in cli("list")["stdout"].splitlines() if f"[HELD {said}]" in ln] == [board.card]
    held = {"code": drift.TRASHED, "detail": "", "text": drift.SENTENCES[drift.TRASHED]}
    assert json.loads(cli("show", board.card, "--json")["stdout"])["linear_hold"] == held
    assert board.fake._IssueUnarchive({"id": iid})[1] is None
    board.sync()
    assert "HELD" not in cli("list")["stdout"] and "linear_hold" not in cli("show", board.card, "--json")["stdout"]


def test_a_board_with_a_trashed_issue_can_still_be_rebuilt(board):
    assert board.fake._IssueArchive({"id": board.issue(board.card)["id"], "trash": True})[1] is None
    assert board.sync()["exit"] == 3
    step = board.rebuild()
    assert step["exit"] == 0 and "staged=4 comments=4" in step["stdout"], step


def test_a_trashed_card_archived_here_is_no_longer_waiting_for_a_claim_but_still_named(board):
    """Its last state cannot be sent, so the board must not go quiet about it."""
    assert board.fake._IssueArchive({"id": board.issue(board.card)["id"], "trash": True})[1] is None
    board.status(board.card, "archived")
    assert _lines(board.sync()) == [f"conflict {board.card}: {drift.TRASHED}"]


def test_a_held_card_cannot_be_claimed(board):
    assert board.fake._IssueArchive({"id": board.issue(board.parent)["id"], "trash": True})[1] is None
    board.sync()
    n = len(board.fake.http)
    step = cli("claim", board.parent)
    assert step["exit"] == 1 and drift.TRASHED in step["stdout"] + step["stderr"], step
    assert not board.ops(n) or set(board.ops(n)) == {"Viewer"}


def test_the_archived_issue_of_a_closed_card_stays_archived_and_is_no_finding(board):
    board.status(board.others[0], "done")
    assert board.sync()["exit"] == 0
    issue = board.issue(board.others[0])
    assert board.fake._IssueArchive({"id": issue["id"]})[1] is None
    step = board.sync()
    assert step["exit"] == 0 and not _lines(step) and issue["archivedAt"], step


def test_an_archived_issue_that_cannot_be_restored_is_named_until_it_is(board):
    issue = board.issue(board.card)
    _archive(board)
    issue["creator"] = PERSON   # not provably ours
    for _ in range(2):
        step = board.sync()
        assert step["exit"] == 3 and _lines(step) == [f"conflict {board.card}: {drift.ARCHIVED}"], step
    assert issue["archivedAt"] and "IssueUnarchive" not in board.fake.http
    with board.open() as conn:
        assert drift.hold(conn, board.card) == (drift.ARCHIVED, drift.SENTENCES[drift.ARCHIVED])
    issue["creator"] = ME
    assert _lines(board.sync()) == [f"pending {board.card}: {drift.ARCHIVED}"]
    assert board.sync()["exit"] == 0 and not issue["archivedAt"]


def test_many_archived_closed_cards_do_not_crowd_out_the_others(board, monkeypatch):
    monkeypatch.setattr(drift, "WINDOW", 2)
    for card in board.others:
        board.status(card, "done")
    assert board.sync()["exit"] == 0
    for card in board.others:
        assert board.fake._IssueArchive({"id": board.issue(card)["id"]})[1] is None
    for _ in range(4):
        assert board.sync()["exit"] == 0
        asked = [v for op, v in board.fake.requests if op == "Issues"][-1]
        assert len(asked["driftIssues"]) <= 2 and len(asked["driftComments"]) <= 2
    _delete_issue(board)
    seen = [line for _ in range(3) for line in _lines(board.sync())]
    assert seen == [f"pending {board.card}: {drift.DELETED}"]


def test_every_held_card_gets_its_turn(board, monkeypatch):
    monkeypatch.setattr(drift, "WINDOW", 2)   # one place for a held card in a run
    issues = [board.issue(card) for card in sorted(board.cards)[-2:]]
    for issue in issues:
        board.fake.person_edit(issue["id"], team=OTHER_TEAM)
        issue["creator"] = PERSON
    for _ in range(4):
        board.sync()
    with board.open() as conn:
        assert len(drift._known(conn)) == 2
        board.fake.person_edit(issues[1]["id"], team=TEAM)   # a person moves the last one back
        issues[1]["creator"] = ME
        for _ in range(3):
            board.sync()
        assert list(drift._known(conn)) == [sorted(board.cards)[-2]]
        assert lo.card_state(conn, max(board.cards)) == lo.CONFIRMED


def _closed_and_archived(b: Board) -> dict:
    b.status(b.others[0], "done")
    assert b.sync()["exit"] == 0
    issue = b.issue(b.others[0])
    assert b.fake._IssueArchive({"id": issue["id"]})[1] is None
    return issue


@pytest.mark.parametrize("seen", [False, True])
def test_a_deleted_comment_of_an_archived_closed_card_is_sent_again(board, seen):
    issue, card = _closed_and_archived(board), board.others[0]
    if seen:   # the archive was noted by an earlier run
        assert board.sync()["exit"] == 0
    lost = board.comment(card)
    del board.fake.comments[lost]
    step = board.sync()
    assert step["exit"] == 3 and _lines(step) == [f"pending {card}: {drift.COMMENT_DELETED}"], step
    assert lost in board.fake.comments and issue["archivedAt"]
    assert board.sync()["exit"] == 0
    step = board.rebuild()
    assert step["exit"] == 0 and "staged=4 comments=4" in step["stdout"], step


@pytest.mark.parametrize("trash", [False, True])
def test_a_deleted_comment_that_cannot_be_sent_again_is_named_and_not_certified(board, monkeypatch, trash):
    issue, card = _closed_and_archived(board), board.others[0]
    issue["trashed"] = trash or None
    monkeypatch.setattr(RecoveryLinear, "_CommentCreate", lambda self, v: ({"commentCreate": None}, "Issue is archived"))
    del board.fake.comments[board.comment(card)]
    for _ in range(2):
        step = board.sync()
        assert step["exit"] == 3 and any(card in line for line in _lines(step)), step
        assert "checkpoint: confirmed" not in step["stdout"]
    step = board.rebuild()
    assert step["exit"] == 3 and "checkpoint is" in step["stderr"], step


def test_comments_that_are_archived_with_their_issue_are_no_finding(board):
    _closed_and_archived(board)
    board.fake.comments[board.comment(board.others[0])]["archivedAt"] = "2026-12-16T10:00:00.000Z"
    assert board.sync()["exit"] == 0
    n = len(board.fake.http)
    assert board.sync()["exit"] == 0 and board.ops(n) == ["Viewer", "Issues"]   # known by now: no second read


def test_a_comment_archived_by_itself_is_a_finding(board):
    board.fake.comments[board.comment(board.card)]["archivedAt"] = "2026-12-16T10:00:00.000Z"
    assert f"pending {board.card}: {drift.COMMENT_DELETED}" in _lines(board.sync())


def test_an_issue_found_gone_by_its_comment_alone_is_repaired_in_that_run(board, monkeypatch):
    """The window holds the last card's comment and not the card."""
    last = max(board.cards)
    with board.open() as conn:
        key = next(k for k, in conn.execute("SELECT CAST(id AS TEXT) FROM task_comments WHERE task_id = ?", (last,)))
        asked = drift.Window({}, {key: board.comment(last)}, {"card": "", "comment": "", "held": ""})
    monkeypatch.setattr(drift, "window", lambda conn, parts: asked)
    board.fake.purge(board.issue(last)["id"])
    step = board.sync()
    assert _lines(step) == [f"pending {last}: {drift.DELETED}"] and board.issue(last)["creator"] == ME, step
    step = board.rebuild()
    assert step["exit"] == 0 and "staged=4 comments=4 active_links=1" in step["stdout"], step


def test_a_board_bigger_than_the_window_is_walked_in_turns(board, monkeypatch):
    monkeypatch.setattr(drift, "WINDOW", 1)
    last = max(board.cards)
    del board.fake.comments[board.comment(last)]
    codes = [line for _ in range(6) for line in _lines(board.sync())]
    assert codes == [f"pending {last}: {drift.COMMENT_DELETED}"]
    assert board.sync()["exit"] == 0


def test_an_issue_moved_away_that_is_not_provably_ours_is_held_and_never_written(board):
    issue = board.issue(board.card)
    _move(board)
    issue["creator"] = PERSON
    n = len(board.fake.http)
    step = board.sync()
    assert step["exit"] == 3 and _lines(step) == [f"conflict {board.card}: {drift.MOVED}"], step
    assert issue["team"] == OTHER_TEAM and not {"WriteBatch", "IssueUpdate"} & set(board.ops(n))
    assert "checkpoint: confirmed" not in step["stdout"]   # a rebuild could not find it
    step = board.rebuild()
    assert step["exit"] == 3 and "checkpoint is" in step["stderr"], step


@pytest.mark.parametrize("change, code", [
    (lambda fake: fake.purge(NATIVE), drift.DELETED),
    (lambda fake: fake.person_edit(NATIVE, team=OTHER_TEAM), drift.MOVED),
    (lambda fake: fake._IssueArchive({"id": NATIVE}), drift.ARCHIVED),
    (lambda fake: fake._IssueArchive({"id": NATIVE, "trash": True}), drift.TRASHED)])
def test_a_persons_own_issue_is_named_and_never_made_moved_or_written(
        tmp_path, monkeypatch, all_assignees_spawnable, change, code):
    fake = RecoveryLinear()
    _inject(monkeypatch, fake)
    _intake_board(tmp_path, monkeypatch, creators=[PERSON])
    config = kb.kanban_home() / "config.yaml"
    config.write_text(config.read_text(encoding="utf-8") + SWITCH, encoding="utf-8")
    _native(fake)
    assert Board.sync()["exit"] == 0
    with Board.open() as conn:
        card = _candidate(conn)
    change(fake)
    before, n = json.dumps([fake.issues, fake.comments], sort_keys=True), len(fake.http)
    for _ in range(2):
        step = Board.sync()
        assert step["exit"] == 3 and _lines(step) == [f"conflict {card}: {code}"], step
    assert json.dumps([fake.issues, fake.comments], sort_keys=True) == before
    assert set(fake.http[n:]) <= {"Viewer", "Issues", "DriftRead"}


def test_a_reply_that_lags_is_no_finding(board, monkeypatch):
    real = RecoveryLinear._drift
    monkeypatch.setattr(RecoveryLinear, "_drift", lambda self, v: {
        "driftIssues": {"nodes": []}, "driftComments": {"nodes": []}, "driftTeam": None} if real(self, v) else {})
    n = len(board.fake.http)
    step = board.sync()
    assert step["exit"] == 0 and not _lines(step), step
    assert board.ops(n) == ["Viewer", "Issues", "DriftRead"]


def test_an_untouched_board_costs_no_request_more(board):
    n = len(board.fake.http)
    assert board.sync()["exit"] == 0
    assert board.ops(n) == ["Viewer", "Issues"]


@pytest.mark.parametrize("answer", ["error", "http400"])
@pytest.mark.parametrize("as_of", [False, True])
def test_a_check_linear_refuses_does_not_stop_the_poll_and_is_said(
        tmp_path, monkeypatch, all_assignees_spawnable, answer, as_of):
    board = Board(tmp_path, monkeypatch, extra="        checkpoint_as_of: true\n" * as_of)
    post = RecoveryLinear.post

    def refuse(self, url, body, headers, timeout):
        request = json.loads(body)
        if "driftIssues" in request["variables"]:
            self.http.append("refused")
            text = json.dumps({"errors": [{"message": "Query too complex"}],
                               **({"data": None} if answer == "http400" else {"data": {}})})
            return (400 if answer == "http400" else 200), {}, text.encode()
        return post(self, url, body, headers, timeout)

    monkeypatch.setattr(RecoveryLinear, "post", refuse)
    del board.fake.comments[board.comment(board.parent)]   # what this run cannot know
    board.fake.person_edit(board.issue(board.card)["id"], title="a person's title")
    n = len(board.fake.http)
    step = board.sync()
    assert step["exit"] == 3 and "drift: not checked: request refused" in step["stdout"], step
    assert board.ops(n)[:3] == ["Viewer", "refused", "Issues"] and "checkpoint: confirmed" not in step["stdout"]
    with board.open() as conn:
        assert kb.get_task(conn, board.card).title == "a person's title"


def test_a_dry_run_says_it_and_changes_nothing(board):
    _move(board)
    before = json.dumps([board.fake.issues, board.fake.comments], sort_keys=True)
    step = board.sync("--dry-run")
    assert step["exit"] == 3 and f"{board.card}: {drift.MOVED}" in step["stdout"], step
    assert json.dumps([board.fake.issues, board.fake.comments], sort_keys=True) == before
    with board.open() as conn, pytest.raises(sqlite3.OperationalError):
        conn.execute("SELECT * FROM kanban_linear_out_drift")


def test_a_removed_link_does_not_come_back_with_its_issue(board):
    with board.open() as conn:
        assert kb.unlink_tasks(conn, board.parent, board.card)
    assert board.sync()["exit"] == 0
    _delete_issue(board)
    assert _lines(board.sync()) == [f"pending {board.card}: {drift.DELETED}"]
    assert board.sync()["exit"] == 0
    step = board.rebuild()
    assert step["exit"] == 0 and "staged=4 comments=4 active_links=0" in step["stdout"], step


@pytest.mark.parametrize("as_of", [False, True])
def test_a_link_removed_before_its_issue_was_deleted_does_not_wait_for_ever(
        tmp_path, monkeypatch, all_assignees_spawnable, as_of):
    board = Board(tmp_path, monkeypatch, extra="        checkpoint_as_of: true\n" * as_of)
    with board.open() as conn:
        assert kb.unlink_tasks(conn, board.parent, board.card)
    _delete_issue(board)   # before the removal was sent
    assert board.sync()["exit"] == 3
    step = board.sync()
    assert step["exit"] == 0 and "checkpoint: confirmed" in step["stdout"], step
    step = board.rebuild()
    assert step["exit"] == 0 and "staged=4 comments=4 active_links=0" in step["stdout"], step


def test_an_edited_comment_of_a_deleted_issue_is_not_sent_under_its_old_id(board):
    lost = board.comment(board.card)
    with board.open() as conn, kb.write_txn(conn):
        conn.execute("UPDATE task_comments SET body = 'changed here' WHERE task_id = ?", (board.card,))
        conn.execute("INSERT INTO task_comments (task_id, author, body, created_at) VALUES (?, 'lane-a', 'a later note', 1)",
                     (board.card,))
    _delete_issue(board)
    for _ in range(2):
        step = board.sync()
        assert step["exit"] == 3 and any("comment_edit_append_only" in line for line in _lines(step)), step
    assert board.issue(board.card)["creator"] == ME and lost not in board.fake.comments   # the rest is back
    assert "a later note" in [c["body"] for c in board.fake.comments.values()]
    assert "changed here" not in board.fake.sent_text()


@pytest.mark.parametrize("as_of", [False, True])
def test_an_edited_comment_that_is_also_deleted_stays_the_refusal_it_was(
        tmp_path, monkeypatch, all_assignees_spawnable, as_of):
    board = Board(tmp_path, monkeypatch, extra="        checkpoint_as_of: true\n" * as_of)
    with board.open() as conn, kb.write_txn(conn):
        conn.execute("UPDATE task_comments SET body = 'changed here' WHERE task_id = ?", (board.card,))
    _delete_comment(board)
    step = board.sync()
    assert step["exit"] == 3 and any("comment_edit_append_only" in line for line in _lines(step)), step
    assert ("checkpoint: confirmed" in step["stdout"]) == as_of   # such a checkpoint names what Linear lacks
    step = board.rebuild()
    assert step["exit"] == (0 if as_of else 3), step
    assert (f"{board.card}: 1 comment(s)" in step["stdout"]) if as_of else ("checkpoint is" in step["stderr"]), step


SETTINGS = {"autoArchivePeriod": 6, "autoClosePeriod": 3, "autoCloseParentIssues": True, "autoCloseChildIssues": False}


def test_team_settings_that_move_issues_are_said_in_one_line_at_no_request(board):
    assert "team settings:" not in board.sync()["stdout"]
    board.fake.team_settings = SETTINGS
    n = len(board.fake.http)
    step = board.sync()
    assert step["exit"] == 0 and board.ops(n) == ["Viewer", "Issues"]
    assert [ln for ln in step["stdout"].splitlines() if ln.startswith("team settings:")] == [
        "team settings: Linear by itself archives closed issues after 6 month(s); closes idle issues after 3 month(s); "
        "closes a parent with its last sub-issue"]
    assert all(name in board.fake.issue_queries[-1] for name in SETTINGS)


# --- the switch: kanban.linear.boards.<slug>.drift_check -------------------------------------------------------------

def _trash(b: Board) -> None:
    assert b.fake._IssueArchive({"id": b.issue(b.card)["id"], "trash": True})[1] is None


@pytest.mark.parametrize("change", [_delete_comment, _delete_issue, _archive, _trash, _move])
def test_without_the_switch_nothing_is_asked_said_or_written(tmp_path, monkeypatch, all_assignees_spawnable, change):
    board = Board(tmp_path, monkeypatch, on=False)
    board.fake.team_settings = SETTINGS
    change(board)
    before, n = json.dumps([board.fake.issues, board.fake.comments], sort_keys=True), len(board.fake.http)
    step = board.sync()
    assert step["exit"] == 0 and not _lines(step) and "drift" not in step["stdout"], step
    assert "team settings:" not in step["stdout"] and board.ops(n) == ["Viewer", "Issues"]
    assert json.dumps([board.fake.issues, board.fake.comments], sort_keys=True) == before
    assert not any("drift" in query for query in board.fake.issue_queries)
    assert not any({"ni", "nc"} & set(v) for op, v in board.fake.requests if op == "Issues")
    with board.open() as conn:
        assert not conn.execute("SELECT name FROM sqlite_master WHERE name LIKE 'kanban_linear_out_drift%'").fetchall()


def test_a_card_held_while_the_switch_was_on_stays_held_after_it_is_off(board):
    _trash(board)
    assert board.sync()["exit"] == 3
    config = kb.kanban_home() / "config.yaml"
    config.write_text(config.read_text(encoding="utf-8").replace(SWITCH, ""), encoding="utf-8")
    with board.open() as conn:
        kb.add_comment(conn, board.card, "lane-a", "a later note")
    n = len(board.fake.http)
    step = board.sync()
    assert step["exit"] == 3 and _lines(step) == [f"conflict {board.card}: {drift.TRASHED}"], step
    assert board.ops(n) == ["Viewer", "Issues"] and f"[HELD {drift.TRASHED}" in cli("list")["stdout"]


@pytest.mark.parametrize("value", ["yes please", "1", "[]"])
def test_a_switch_that_is_no_boolean_refuses_the_sync(board, value):
    config = kb.kanban_home() / "config.yaml"
    config.write_text(config.read_text(encoding="utf-8").replace("drift_check: true", f"drift_check: {value}"),
                      encoding="utf-8")
    n = len(board.fake.http)
    step = board.sync()
    assert step["exit"] == 2 and "default.drift_check must be a boolean" in step["stderr"], step
    assert not board.ops(n)


# --- a pause for Linear's request quota ------------------------------------------------------------------------------

RATELIMITED = json.dumps({"errors": [{"message": "Rate limit exceeded", "extensions": {"code": "RATELIMITED"}}]}).encode()


def _pause(monkeypatch, *ops: str) -> list:
    """Linear refuses the next request of ``ops`` for the hour's quota, once; the run that sent it sends nothing more."""
    post, left = RecoveryLinear.post, [*ops]

    def limited(self, url, raw, headers, timeout):
        if json.loads(raw)["operationName"] not in left:
            return post(self, url, raw, headers, timeout)
        left.clear()
        self.http.append("paused")
        return 429, {"retry-after": "120"}, RATELIMITED
    monkeypatch.setattr(RecoveryLinear, "post", limited)
    return left


@pytest.mark.parametrize("as_of", [False, True])
@pytest.mark.parametrize("change, code, op", [
    (_delete_comment, drift.COMMENT_DELETED, "DriftRead"), (_delete_issue, drift.DELETED, "DriftRead"),
    (_move, drift.MOVED, "IssueUpdate"), (_archive, drift.ARCHIVED, "IssueUnarchive")])
def test_a_pause_in_the_check_is_no_finding_and_no_failure_and_the_next_run_goes_on(
        tmp_path, monkeypatch, all_assignees_spawnable, change, code, op, as_of):
    board = Board(tmp_path, monkeypatch, extra="        checkpoint_as_of: true\n" * as_of)
    change(board)
    _pause(monkeypatch, op)
    step = board.sync()
    assert step["exit"] == 0 and not _lines(step) and "quota paused until " in step["stdout"], step
    assert "drift:" not in step["stdout"] and "poll: pages=" in step["stdout"] and board.fake.http[-1] == "paused"
    assert "checkpoint: confirmed" not in step["stdout"]   # what the check did not see is not certified
    with board.open() as conn:
        assert drift.hold(conn, board.card) is None and lo.card_state(conn, board.card) == lo.CONFIRMED
    step = board.sync()
    assert step["exit"] == 3 and _lines(step) == [f"pending {board.card}: {code}"], step
    assert board.sync()["exit"] == 0
    step = board.rebuild()
    assert step["exit"] == 0 and "staged=4 comments=4 active_links=1" in step["stdout"], step


@pytest.mark.parametrize("as_of", [False, True])
def test_a_pause_at_the_end_of_a_repair_certifies_no_checkpoint(tmp_path, monkeypatch, all_assignees_spawnable, as_of):
    board = Board(tmp_path, monkeypatch, extra="        checkpoint_as_of: true\n" * as_of)
    with board.open() as conn:
        assert kb.unlink_tasks(conn, board.parent, board.card)
    assert board.sync()["exit"] == 0
    _delete_issue(board)
    settle, refused = drift.settle, _pause(monkeypatch)
    with monkeypatch.context() as once:
        once.setattr(drift, "settle", lambda conn, tr: (refused.append("Issue"), settle(conn, tr))[1])
        step = board.sync()
    assert board.fake.http[-1] == "paused" and _lines(step) == [f"pending {board.card}: {drift.DELETED}"], step
    assert "checkpoint: confirmed" not in step["stdout"], step
    assert "checkpoint: confirmed" in board.sync()["stdout"]
    step = board.rebuild()
    assert step["exit"] == 0 and "staged=4 comments=4 active_links=0" in step["stdout"], step


@pytest.mark.parametrize("change, code", [(_delete_comment, drift.COMMENT_DELETED), (_delete_issue, drift.DELETED)])
def test_a_repair_that_was_begun_is_finished_after_the_switch_is_off(board, monkeypatch, change, code):
    change(board)
    _pause(monkeypatch, "WriteBatch")
    step = board.sync()   # found, and the sending of it paused
    assert f"pending {board.card}: {code}" in _lines(step) and board.fake.http[-1] == "paused", step
    config = kb.kanban_home() / "config.yaml"
    config.write_text(config.read_text(encoding="utf-8").replace(SWITCH, ""), encoding="utf-8")
    step = board.sync()
    assert step["exit"] == 0 and "checkpoint: confirmed" in step["stdout"], step
    with board.open() as conn:
        assert drift.hold(conn, board.card) is None and lo.card_state(conn, board.card) == lo.CONFIRMED
    step = board.rebuild()
    assert step["exit"] == 0 and "staged=4 comments=4 active_links=1" in step["stdout"], step


@pytest.mark.parametrize("status", [400, 429])
def test_a_refusal_for_quota_is_the_polls_own_and_is_not_asked_again_without_the_check(board, monkeypatch, status):
    """Linear answers HTTP 400 with the code RATELIMITED when the hour's requests are used up."""
    asked, post = [], RecoveryLinear.post

    def limited(self, url, raw, headers, timeout):
        request = json.loads(raw)
        if request["operationName"] != "Issues":
            return post(self, url, raw, headers, timeout)
        asked.append("driftIssues" in request["variables"])
        return status, {"retry-after": "0"}, RATELIMITED

    monkeypatch.setattr(RecoveryLinear, "post", limited)
    step = board.sync()
    assert asked and all(asked), asked
    assert "poll: pages=" not in step["stdout"] and "drift:" not in step["stdout"], step
    assert "checkpoint: confirmed" not in step["stdout"]
