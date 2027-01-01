"""t_3d8f660f: a second enrolment over the issues and the id map an earlier one left. Synthetic, offline, the fake
provider only, with small limits so a few dozen comments meet them."""
from __future__ import annotations

import contextlib
import re
import sys

import pytest

from hermes_cli import kanban_comment_archive as ca, kanban_db as kb, kanban_linear_checkpoint as cp
from hermes_cli import kanban_linear_out as lo, kanban_linear_transport as lt
from hermes_cli.kanban_archive_read import exact_rows
from tests.hermes_cli import linear_fake as lf
from tests.hermes_cli.test_kanban_linear_split_index import CHECKPOINT, _board, _cold, _stored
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


def _take_out(card, *, archive):
    """The comments of ``card`` leave the rolled-back board as the retention job takes them: into the archive, with no
    record of it on the board. Without ``archive`` they are just gone."""
    path = kb.kanban_db_path().with_name(ca.ARCHIVE_NAME)
    with contextlib.closing(kb.connect()) as conn, kb.write_txn(conn):
        rows = exact_rows(conn, "SELECT * FROM task_comments WHERE task_id = ? ORDER BY id", (card,))
        if archive:
            with ca._archive(path, write=True) as arch:
                ca._store(arch, list(rows[0]), rows, 1)
        conn.execute("DELETE FROM task_comments WHERE task_id = ?", (card,))
    return rows


def _put_back(rows):
    with contextlib.closing(kb.connect()) as conn, kb.write_txn(conn):
        conn.executemany(f"INSERT INTO task_comments ({', '.join(rows[0])}) VALUES ({', '.join('?' * len(rows[0]))})",
                         [tuple(row.values()) for row in rows])


def test_a_comment_that_left_the_board_while_out_is_refused_by_name(tmp_path, monkeypatch, all_assignees_spawnable):
    """t_48f28107: no checkpoint of such an enrolment could ever confirm. HOT's are nowhere; KEEP's are in the archive, so
    they are no reason to refuse, and the enrolment writes them back (t_938f87d7)."""
    fake = _board(tmp_path, monkeypatch, [3, 2, 1], extra=SWITCHES + CONTINUES)
    assert "checkpoint: confirmed" in cli("linear-sync")["stdout"]
    _status(KEEP, "done")
    assert cli("linear-sync")["exit"] == 0 and _unenrol() == []
    kept, lost = _take_out(KEEP, archive=True), _take_out(HOT, archive=False)
    tables, requests = _rows("SELECT name FROM sqlite_master ORDER BY name"), len(fake.http)
    for step in (cli("linear-sync", "--dry-run"), cli("linear-sync")):
        assert step["exit"] == 2 and "refused (linear_enrol_comment_missing): 2 comment(s) " in step["stderr"], step
        assert "nothing enrolled, nothing sent. kanban-archive.db does not hold them " in step["stderr"], step
        assert [line for line in step["stderr"].splitlines() if line.startswith(ca.ENROL_MISSING)] == [
            f"linear_enrol_comment_missing:unknown/{lost[0]['id']} and 1 more"], step
    assert "WriteBatch" not in fake.http[requests:] and len(fake.comments) == 6
    assert _rows("SELECT name FROM sqlite_master ORDER BY name") == tables

    _put_back(lost)
    step = cli("linear-sync")
    assert step["exit"] == 0 and "checkpoint: confirmed" in step["stdout"] and len(fake.comments) == 6, step
    assert _do(exact_rows, "SELECT * FROM task_comments WHERE task_id = ? ORDER BY id", (KEEP,)) == kept
    assert _cold(tmp_path, monkeypatch, KEEP, HOT)[0]["exit"] == 0


@pytest.mark.parametrize("checkpointed", [True, False])
def test_a_comment_deleted_while_enrolled_is_no_reason_to_refuse(tmp_path, monkeypatch, all_assignees_spawnable, checkpointed):
    """Capture keeps its text, and the next enrolment takes that over, also from one that had no checkpoint."""
    _board(tmp_path, monkeypatch, [3, 2], extra=SWITCHES + CONTINUES)
    cfg = kb.kanban_home() / "config.yaml"
    config = cfg.read_text()
    if not checkpointed:
        cfg.write_text(config.replace(CHECKPOINT + SWITCHES, ""))
    assert ("checkpoint: confirmed" in cli("linear-sync")["stdout"]) == checkpointed
    _take_out(KEEP, archive=False)
    assert cli("linear-sync")["exit"] == 0 and _unenrol() == []
    cfg.write_text(config)
    step = cli("linear-sync")
    assert step["exit"] == 0 and "checkpoint: confirmed" in step["stdout"], step
    assert _cold(tmp_path, monkeypatch, KEEP)[0]["exit"] == 0


def test_the_missing_comments_of_many_cards_are_counted(tmp_path, monkeypatch, all_assignees_spawnable):
    _board(tmp_path, monkeypatch, [1] * 23, extra=SWITCHES + CONTINUES)
    assert "checkpoint: confirmed" in cli("linear-sync")["stdout"] and _unenrol() == []
    for n in range(23):
        _take_out(f"t_{n:08x}", archive=True)
        _delete_the_row(f"t_{n:08x}")
    said = cli("linear-sync")["stderr"].splitlines()
    assert len([line for line in said if line.startswith(ca.ENROL_MISSING)]) == 20 and "and 3 more card(s)" in said, said


def test_a_card_deleted_while_out_is_named(rolled_back):
    """With its comments: the switch goes on with everything, so it is refused. Without the switch it is left behind."""
    assert cli("archive", CLOSED)["exit"] == cli("archive", "--rm", CLOSED)["exit"] == 0
    step = cli("linear-sync")
    assert step["exit"] == 2 and "refused (linear_enrol_comment_missing): 4 comment(s) " in step["stderr"], step
    assert f"cards deleted from the board since: {CLOSED}\n" in step["stderr"], step
    cfg = kb.kanban_home() / "config.yaml"
    cfg.write_text(cfg.read_text().replace(CONTINUES, ""))
    step = cli("linear-sync")
    assert f"out of scope here: {CLOSED} (deleted)" in step["stdout"], step
    assert f"a mapped card is missing or excluded: {CLOSED}, {REOPENED}\n" in step["stdout"], step


def test_a_card_deleted_while_out_is_named_when_its_comments_were_deleted_before(tmp_path, monkeypatch, all_assignees_spawnable):
    """What capture kept of a comment is no use without its card: nothing reads it back, so it is refused as well."""
    fake = _board(tmp_path, monkeypatch, [3, 2], extra=SWITCHES + CONTINUES)
    assert "checkpoint: confirmed" in cli("linear-sync")["stdout"]
    kept = _take_out(KEEP, archive=False)
    assert cli("linear-sync")["exit"] == 0 and _unenrol() == []
    assert cli("archive", KEEP)["exit"] == cli("archive", "--rm", KEEP)["exit"] == 0
    requests, step = len(fake.http), cli("linear-sync")
    assert step["exit"] == 2 and f"\n{ca.ENROL_MISSING}:{KEEP}/{kept[0]['id']} and 2 more\n" in step["stderr"], step
    assert f"cards deleted from the board since: {KEEP}\n" in step["stderr"] and "WriteBatch" not in fake.http[requests:], step


def _delete_the_row(card):
    """A raw maintenance delete: the card's row goes, its comments stay in the live table."""
    with contextlib.closing(kb.connect()) as conn, kb.write_txn(conn):
        conn.execute("DELETE FROM tasks WHERE id = ?", (card,))


def test_a_comment_that_outlived_its_card_in_the_live_table_is_refused_by_name(tmp_path, monkeypatch, all_assignees_spawnable):
    """t_c59cf230: capture reads such a row as gone, so it is as missing as one that left the board."""
    fake = _board(tmp_path, monkeypatch, [3, 2], extra=SWITCHES + CONTINUES)
    assert "checkpoint: confirmed" in cli("linear-sync")["stdout"] and _unenrol() == []
    _delete_the_row(KEEP)
    (first, count), = _rows(f"SELECT MIN(id), COUNT(*) FROM task_comments WHERE task_id = '{KEEP}'")
    assert count == 3
    requests, step = len(fake.http), cli("linear-sync")
    assert step["exit"] == 2 and "refused (linear_enrol_comment_missing): 3 comment(s) " in step["stderr"], step
    assert f"\n{ca.ENROL_MISSING}:{KEEP}/{first} and 2 more\n" in step["stderr"], step
    assert f"cards deleted from the board since: {KEEP}\n" in step["stderr"] and "WriteBatch" not in fake.http[requests:], step


@pytest.mark.parametrize("raw", [False, True])
def test_a_new_checkpoint_takes_no_comment_over_whose_card_is_gone(tmp_path, monkeypatch, all_assignees_spawnable, raw):
    """t_c59cf230: without reenrol_continues nothing is refused. The deleted card is named, and none of its comments waits
    for a read-back that cannot come: the next roll-back has none to name."""
    _board(tmp_path, monkeypatch, [3, 2], extra=SWITCHES)
    cfg = kb.kanban_home() / "config.yaml"
    config = cfg.read_text()
    cfg.write_text(config.replace(CHECKPOINT + SWITCHES, ""))
    assert cli("linear-sync")["exit"] == 0
    if not raw:
        _take_out(KEEP, archive=False)
        assert cli("linear-sync")["exit"] == 0
    assert _unenrol() == []
    _delete_the_row(KEEP)
    cfg.write_text(config)
    step = cli("linear-sync")
    assert f"out of scope here: {KEEP} (deleted)" in step["stdout"], step
    assert f"a mapped card is missing or excluded: {KEEP}\n" in step["stdout"], step
    assert _rows("SELECT * FROM kanban_capture_retained") == []
    assert _unenrol() == []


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
