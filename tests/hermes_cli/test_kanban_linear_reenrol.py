"""t_3d8f660f: a second enrolment over the issues and the id map an earlier one left. Synthetic, offline, the fake
provider only, with small limits so a few dozen comments meet them."""
from __future__ import annotations

import contextlib
import re
import sys

import pytest

from hermes_cli import kanban_db as kb, kanban_linear_checkpoint as cp, kanban_linear_out as lo
from hermes_cli import kanban_linear_transport as lt
from tests.hermes_cli import linear_fake as lf
from tests.hermes_cli.test_kanban_linear_split_index import _board, _cold, _stored
from tests.hermes_cli.test_kanban_linear_w5 import cli

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="fcntl board sync lock")
SWITCHES = "        checkpoint_as_of: true\n        withheld_texts: true\n"
CONTINUES = "        reenrol_continues: true\n"
KEEP, HOT, CLOSED, REOPENED, EDITED, LOST, CHILD = CARDS = [f"t_{i:08x}" for i in range(7)]


def _do(verb, *args, **kwargs):
    with contextlib.closing(kb.connect()) as conn:
        return verb(conn, *args, **kwargs)


def _status(card, status):
    with contextlib.closing(kb.connect()) as conn, kb.write_txn(conn):
        conn.execute("UPDATE tasks SET status = ? WHERE id = ?", (status, card))


def _rows(sql):
    return _do(lambda conn: [tuple(r) for r in conn.execute(sql)])


def _unenrol():
    """Rolled back as the operator does it: each unconfirmed revision named, after the refusal that lists them."""
    step = cli("linear-unenrol")
    names = re.findall(r"'((?:card|comment|link):[^']+)'", step["stderr"])
    if names:
        step = cli("linear-unenrol", *(arg for name in names for arg in ("--name", name)))
    assert step["exit"] == 0, step
    return names


@pytest.fixture
def rolled_back(tmp_path, monkeypatch, all_assignees_spawnable, request):
    """Seven cards in Linear, HOT at the limit of its issue with 15 comments more, a comment of LOST there that was
    never read back; then rolled back. The cap of a card is below what HOT has in Linear from here on."""
    clock = lf.Clock.install(monkeypatch)
    fake = _board(tmp_path, monkeypatch, [3, 45, 4, 2, 2, 2, 1], extra=SWITCHES + getattr(request, "param", CONTINUES))
    _do(kb.link_tasks, CLOSED, CHILD, kind="derived-from")
    _do(kb.link_tasks, KEEP, EDITED, kind="derived-from")
    fake.issue_comments = 30
    monkeypatch.setattr(lo, "SPLIT_MAX_COMMENTS", 60)
    clock.sync(cli)
    _status(REOPENED, "done")
    assert cli("linear-sync")["exit"] == 3                                   # HOT's comments: Linear takes no more
    _do(kb.add_comment, LOST, "lane-a", "landed, never read back")
    fake.limit_fails_batch = False                                           # else HOT's refusal takes it along
    write = fake._write_batch
    fake._write_batch = lambda *args: (write(*args), setattr(fake, "fail_readback", True))[0]
    assert f"pending {LOST}: " in cli("linear-sync")["stdout"]
    fake._write_batch, fake.fail_readback = write, False
    assert len(_unenrol()) == 16 and len(fake.issues) == 7 and len(fake.comments) == 45
    monkeypatch.setattr(lo, "SPLIT_MAX_COMMENTS", 28)
    return fake


def _issues(fake):
    """``{card: its issue}``; an issue per card, no more."""
    ids = {card: lt.linear_id(rid) for card, rid in _rows("SELECT key, remote_id FROM kanban_linear_out_sent WHERE kind = 'card'")}
    assert sorted(ids.values()) == sorted(fake.issues)
    return {card: fake.issues[iid] for card, iid in ids.items()}


def _assert_same(fake, *, past):
    """Every issue shows its card as it is now, and holds each of its comments once, without the ``past`` ones."""
    issues, comments = _issues(fake), {}
    for card, status, title in _rows("SELECT id, status, title FROM tasks"):
        assert (issues[card]["state"], issues[card]["title"]) == (f"state-{status}", title), card
    past_ids = _do(lo.comments_past_cap)
    assert {card: len(ids) for card, ids in past_ids.items()} == past
    for cid, card, body in _rows("SELECT id, task_id, body FROM task_comments"):
        if str(cid) not in past_ids.get(card, ()):
            comments.setdefault(card, []).append(body)
    for card, issue in issues.items():
        there = fake._comments_of(issue["id"])
        assert sorted(c["body"] for c in there) == sorted(comments.get(card, [])), card
        assert {e["id"] for e in _stored(fake, card)[0].values()} == {c["id"] for c in there}, card


def _change_the_board():
    new = _do(kb.create_task, title="bravo card", body="made while out")
    for card in (KEEP, HOT, CLOSED, new):
        _do(kb.add_comment, card, "lane-b", "written while out")
    _status(CLOSED, "done")
    _status(REOPENED, "ready")
    _do(kb.edit_task, EDITED, title="alpha card, edited while out")
    _do(kb.unlink_tasks, KEEP, EDITED)
    return new


def test_a_second_enrolment_goes_on_where_the_first_one_stopped(rolled_back, tmp_path, monkeypatch):
    fake, new = rolled_back, _change_the_board()
    requests, creates = len(fake.http), len([op for op in fake.ops() if op == "IssueCreate"])
    step = cli("linear-sync")
    assert step["exit"] == 0 and "cards: included=8 excluded=0" in step["stdout"].splitlines(), step
    assert "; not confirmed in Linear yet: 0 card(s); projected" in step["stdout"] and "issues: " not in step["stdout"], step
    assert len([op for op in fake.ops() if op == "IssueCreate"]) == creates + 1
    assert len(fake.issues) == 8 and len(fake.comments) == 45 + 3            # HOT's new one is past the cap
    _assert_same(fake, past={HOT: 16})
    assert len(fake.http) - requests <= 14, fake.http[requests:]
    (removed,) = [link for issue in fake.issues.values() for a in issue["attachments"].values()
                  for link in a["metadata"].get("links", {}).values() if link.get("deleted")]
    assert removed == {"kind": "link", "key": f"{KEEP}>{EDITED}", "deleted": True, "removed_kind": "derived-from"}

    assert cp.read(cp._path(kb.kanban_db_path().resolve()))["state"] == "clean"
    rebuilt, shown, _ = _cold(tmp_path, monkeypatch, *CARDS, new)
    assert rebuilt["exit"] == 0 and "staged=8 comments=48 active_links=1 removed_pairs=1" in rebuilt["stdout"], rebuilt
    local = dict(_rows("SELECT id, title FROM tasks"))
    assert {v["task"]["id"]: v["task"]["title"] for v in shown} == local
    assert shown[CARDS.index(CLOSED)]["recovery"]["record"]["status"] == "done"

    quiet = len(fake.http)
    assert "checkpoint: confirmed" in cli("linear-sync")["stdout"] and "WriteBatch" not in fake.http[quiet:]
    for _ in range(2):                                                       # and a third and a fourth one
        assert _unenrol() == []
        assert "checkpoint: confirmed" in cli("linear-sync")["stdout"]
    assert len(fake.issues) == 8 and len(fake.comments) == 48


@pytest.mark.parametrize("rolled_back", [""], indirect=True)
def test_without_the_switch_the_closed_card_is_named_and_nothing_is_certified(rolled_back):
    fake = rolled_back
    _change_the_board()
    step = cli("linear-sync")
    assert f"issues: 1 in Linear no longer follow their card, which is out of scope here: {CLOSED} (done)" in step["stdout"], step
    assert f"checkpoint: unavailable: a mapped card is missing or excluded: {CLOSED}\n" in step["stdout"], step
    assert _issues(fake)[CLOSED]["state"] == "state-ready"
    assert len(fake.issues) == 8 and len(fake.comments) == 45 + 2
    assert _unenrol() == [f"link:{CLOSED}>{CHILD}"]                          # the way out: roll back, switch on, enrol
    cfg = kb.kanban_home() / "config.yaml"
    cfg.write_text(cfg.read_text() + CONTINUES)
    assert "checkpoint: confirmed" in cli("linear-sync")["stdout"]
    _assert_same(fake, past={HOT: 16})


def test_a_card_deleted_while_out_is_named(rolled_back):
    assert cli("archive", CLOSED)["exit"] == cli("archive", "--rm", CLOSED)["exit"] == 0
    step = cli("linear-sync")
    assert f"out of scope here: {CLOSED} (deleted)" in step["stdout"], step
    assert f"a mapped card is missing or excluded: {CLOSED}\n" in step["stdout"], step


def test_over_the_cap_with_the_kept_cards_is_refused_by_name_before_anything_is_sent(rolled_back, monkeypatch):
    fake, requests, tables = rolled_back, len(rolled_back.http), _rows("SELECT name FROM sqlite_master ORDER BY name")
    _status(CLOSED, "done")
    _status(REOPENED, "ready")
    monkeypatch.setattr(lo, "SPLIT_MAX_CARDS", 6)
    step = cli("linear-sync")
    assert step["exit"] == 2 and "WriteBatch" not in fake.http[requests:], step
    assert "refused (linear_enrol_too_large): 7 active card(s) (cap 6)" in step["stderr"], step
    assert ("nothing enrolled, nothing sent. Without reenrol_continues: 6; it keeps these closed cards, which have an "
            f"issue: {CLOSED}\n") in step["stderr"], step
    assert _rows("SELECT name FROM sqlite_master ORDER BY name") == tables
    cfg = kb.kanban_home() / "config.yaml"
    cfg.write_text(cfg.read_text().replace(CONTINUES, ""))                   # the other way in: it fits, and is named
    assert f"out of scope here: {CLOSED} (done)" in cli("linear-sync")["stdout"]


def test_the_dry_run_says_what_the_enrolment_will_send(rolled_back):
    _change_the_board()
    requests = len(rolled_back.requests)
    dry = cli("linear-sync", "--dry-run")
    assert "cards: included=8 excluded=0" in dry["stdout"] and "links=1 (mutating" in dry["stdout"], dry
    assert not [op for op, _ in rolled_back.requests[requests:] if op.endswith(("Create", "Update"))]


def test_a_malformed_switch_is_refused(rolled_back):
    cfg = kb.kanban_home() / "config.yaml"
    cfg.write_text(cfg.read_text().replace("reenrol_continues: true", "reenrol_continues: yes please"))
    step = cli("linear-sync")
    assert step["exit"] == 2 and "reenrol_continues must be a boolean" in step["stderr"], step
