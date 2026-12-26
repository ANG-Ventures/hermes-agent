"""An open card whose Linear issue is archived (t_f80c0382): the sync and the claim restore our own issue, and only it.

A team archives closed issues by itself after some months. Offline: the real ``linear-sync`` and ``claim`` verbs against
the recorded fake; synthetic text only.
"""
from __future__ import annotations

import contextlib
import sys

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_linear_transport as lt
from tests.hermes_cli.linear_fake import ME, NS, ORG, OTHER_TEAM, PERSON, TEAM, MeteredLinear
from tests.hermes_cli.test_kanban_linear_transport import _rid
from tests.hermes_cli.test_kanban_linear_w5 import _inject, cli

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="fcntl board sync lock")
UNARCHIVE = "IssueUnarchive"


class Fake(MeteredLinear):
    """The metered fake with its requests kept."""

    def __init__(self) -> None:
        super().__init__()
        self.requests = []


def _status(card: str, status: str) -> None:
    with contextlib.closing(kb.connect()) as conn, kb.write_txn(conn):
        conn.execute("UPDATE tasks SET status = ? WHERE id = ?", (status, card))


def _note(card: str, text: str) -> None:
    with contextlib.closing(kb.connect()) as conn:
        kb.add_comment(conn, card, "lane-a", text)


def _setup(tmp_path, monkeypatch, *, profile="split", status="done"):
    """An enrolled board with one card in Linear, then in ``status`` on both sides: ``(fake, card, its issue)``."""
    fake = Fake()
    home = tmp_path / "home"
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
        + (f"        enrollment_profile: {profile}\n" if profile else ""), encoding="utf-8")
    _inject(monkeypatch, fake)
    kb.init_db()
    with contextlib.closing(kb.connect()) as conn:
        card = kb.create_task(conn, title="live card", body="text", assignee="lane-a")
    assert _sync()["exit"] == 0
    with contextlib.closing(kb.connect()) as conn:
        issue = fake.issues[_rid(conn, "card", card)]
    if status != "ready":
        _status(card, status)
        assert _sync()["exit"] == 0
    return fake, card, issue


def _sync(*argv: str) -> dict:
    return cli("linear-sync", *argv)


def _archive(fake, issue, **kw) -> None:
    assert fake._IssueArchive({"id": issue["id"], **kw})[1] is None and issue["archivedAt"]


def _writes(fake, since: int) -> list:
    return [op for op, _ in fake.requests[since:] if op != lt.NATIVE_OBSERVATION_OP
            and not lt.DOCS.get(op, "query").startswith("query")]


@pytest.mark.parametrize("profile", ["split", None])
def test_a_reopened_card_gets_its_archived_issue_back_and_is_claimed(
        tmp_path, monkeypatch, all_assignees_spawnable, profile):
    fake, card, issue = _setup(tmp_path, monkeypatch, profile=profile)
    _archive(fake, issue)
    _status(card, "ready")
    n = len(fake.requests)
    step = _sync()
    assert step["exit"] == 0, step
    assert _writes(fake, n)[0] == UNARCHIVE and _writes(fake, n).count(UNARCHIVE) == 1   # before any other write
    assert issue["archivedAt"] is None and issue["state"] == "state-ready"
    step = cli("claim", card)
    assert step["exit"] == 0, step
    assert _writes(fake, n).count(UNARCHIVE) == 1 and len(fake.issues) == 1


def test_a_claim_with_no_sync_between_restores_it_too(tmp_path, monkeypatch, all_assignees_spawnable):
    fake, card, issue = _setup(tmp_path, monkeypatch)
    _archive(fake, issue)
    _status(card, "ready")
    assert cli("claim", card)["exit"] == 0 and issue["archivedAt"] is None


def test_the_claim_restores_an_issue_archived_after_its_card_was_confirmed(
        tmp_path, monkeypatch, all_assignees_spawnable):
    fake, card, issue = _setup(tmp_path, monkeypatch, status="ready")
    _archive(fake, issue)
    n = len(fake.requests)
    step = cli("claim", card)
    assert step["exit"] == 0, step
    assert [op for op, _ in fake.requests[n:]].count(lt.NATIVE_OBSERVATION_OP) == 2
    assert _writes(fake, n)[0] == UNARCHIVE and issue["archivedAt"] is None


@pytest.mark.parametrize("status", ["done", "archived"])
def test_a_card_that_stays_closed_keeps_its_issue_archived(tmp_path, monkeypatch, all_assignees_spawnable, status):
    fake, card, issue = _setup(tmp_path, monkeypatch, status=status)
    _archive(fake, issue)
    n = len(fake.requests)
    assert _sync()["exit"] == 0
    _note(card, "a late note")   # something of the closed card is sent
    _sync()
    assert cli("claim", card)["exit"] == 1
    assert "CommentCreate" in _writes(fake, n) and UNARCHIVE not in _writes(fake, n) and issue["archivedAt"]


def test_an_issue_in_the_trash_stays_there_and_holds_its_card_by_name(tmp_path, monkeypatch, all_assignees_spawnable):
    fake, card, issue = _setup(tmp_path, monkeypatch)
    _archive(fake, issue, trash=True)
    _status(card, "ready")
    _note(card, "a note")
    n = len(fake.requests)
    step = _sync()
    assert step["exit"] == 3 and f"conflict {card}: linear_issue_trashed" in step["stdout"].splitlines(), step
    assert cli("claim", card)["exit"] == 1
    assert _writes(fake, n) == [] and issue["trashed"] is True and issue["state"] == "state-done"
    fake._IssueUnarchive({"id": issue["id"]})   # a person takes it out of the trash
    assert _sync()["exit"] == 0 and cli("claim", card)["exit"] == 0


def test_the_claim_names_a_trashed_issue_of_a_confirmed_card(tmp_path, monkeypatch, all_assignees_spawnable):
    fake, card, issue = _setup(tmp_path, monkeypatch, status="ready")
    _archive(fake, issue, trash=True)
    n = len(fake.requests)
    assert cli("claim", card)["exit"] == 1 and _writes(fake, n) == []
    with contextlib.closing(kb.connect()) as conn:
        event = conn.execute("SELECT payload FROM task_events WHERE task_id = ? AND kind = 'claim_rejected' "
                             "ORDER BY id DESC", (card,)).fetchone()[0]
    assert "linear_native_unknown" in event and f"card {card}: issue_trashed" in event


@pytest.mark.parametrize("change", ["team", "record", "creator"])
def test_an_issue_that_is_not_provably_ours_is_untouched(tmp_path, monkeypatch, all_assignees_spawnable, change):
    fake, card, issue = _setup(tmp_path, monkeypatch)
    _archive(fake, issue)
    if change == "team":
        issue["team"] = OTHER_TEAM
    elif change == "record":
        issue["attachments"].clear()
    else:
        issue["creator"] = PERSON
    _status(card, "ready")
    n = len(fake.requests)
    if change != "team":   # the sync moves an issue of ours back to its team: test_kanban_linear_drift
        assert _sync()["exit"] == 3
    assert cli("claim", card)["exit"] == 1
    assert _writes(fake, n) == [] and issue["archivedAt"]


def test_an_archived_issue_of_nobody_here_is_never_touched(tmp_path, monkeypatch, all_assignees_spawnable):
    fake, card, issue = _setup(tmp_path, monkeypatch, status="ready")
    foreign = {**issue, "id": "00000000-0000-4000-8000-0000000000f0", "attachments": {}, "creator": PERSON, "history": []}
    fake.issues[foreign["id"]] = foreign
    _archive(fake, foreign)
    n = len(fake.requests)
    assert _sync()["exit"] == 0 and cli("claim", card)["exit"] == 0
    assert UNARCHIVE not in _writes(fake, n) and foreign["archivedAt"]


@pytest.mark.parametrize("lost", [True, False])
def test_the_read_after_it_decides_not_the_reply(tmp_path, monkeypatch, all_assignees_spawnable, lost):
    """``lost``: applied, reply lost: the card goes on. Else refused by Linear: held by name, nothing else sent."""
    fake, card, issue = _setup(tmp_path, monkeypatch)
    _archive(fake, issue)
    _status(card, "ready")
    if lost:
        fake.lose.add(UNARCHIVE)
    else:
        fake._IssueUnarchive = lambda v: ({"issueUnarchive": None}, "synthetic refusal")
    n = len(fake.requests)
    step = _sync()
    if lost:
        assert step["exit"] == 0 and issue["state"] == "state-ready", step
    else:
        assert step["exit"] == 3 and f"card {card}: issue_archived" in step["stdout"], step
        assert _writes(fake, n) == [UNARCHIVE]


def test_an_archived_child_holds_only_the_link_of_an_open_parent(tmp_path, monkeypatch, all_assignees_spawnable):
    fake, child, issue = _setup(tmp_path, monkeypatch)
    with contextlib.closing(kb.connect()) as conn:
        parent = kb.create_task(conn, title="parent card", body="text", assignee="lane-a")
    assert _sync()["exit"] == 0
    _archive(fake, issue, trash=True)
    _status(child, "ready")
    with contextlib.closing(kb.connect()) as conn:
        kb.link_tasks(conn, parent, child)
    _note(parent, "a note")
    out = _sync()["stdout"]
    assert f"conflict {child}: linear_issue_trashed" in out and f"pending {parent}: " in out   # the link waits
    assert [c["body"] for c in fake.comments.values()] == ["a note"]


def test_a_status_hold_on_an_archived_issue_can_clear(tmp_path, monkeypatch, all_assignees_spawnable):
    """A person closed the issue, the open card is held for it, then Linear archived the issue: the hold needs its state."""
    fake, card, issue = _setup(tmp_path, monkeypatch, status="ready")
    fake.person_edit(issue["id"], state="state-done")
    assert _sync()["exit"] == 3
    _archive(fake, issue)
    assert _sync()["exit"] == 3 and issue["archivedAt"] is None   # back in Linear, where a person can answer it
    fake.person_edit(issue["id"], state="state-ready")
    assert _sync()["exit"] == 0 and cli("claim", card)["exit"] == 0


@pytest.mark.parametrize("profile", ["split", None])
def test_a_dry_run_counts_it_and_sends_nothing(tmp_path, monkeypatch, all_assignees_spawnable, profile):
    fake, card, issue = _setup(tmp_path, monkeypatch, profile=profile)
    _status(card, "ready")
    plain = _sync("--dry-run")["stdout"]
    _archive(fake, issue)
    n = len(fake.requests)
    step = _sync("--dry-run")
    mutating = [int(out.partition("mutating requests=")[2].partition(")")[0]) for out in (plain, step["stdout"])]
    assert step["exit"] == 0 and mutating[1] == mutating[0] + 1, (plain, step)
    assert _writes(fake, n) == [] and issue["archivedAt"]


def test_an_untouched_board_asks_nothing_more(tmp_path, monkeypatch, all_assignees_spawnable):
    fake, card, issue = _setup(tmp_path, monkeypatch, status="ready")
    n = len(fake.http)
    assert _sync()["exit"] == 0 and fake.http[n:] == ["Issues"]
    _note(card, "a note")
    n = len(fake.http)
    assert _sync()["exit"] == 0 and "Issue" not in fake.http[n:] and issue["creator"] == ME
