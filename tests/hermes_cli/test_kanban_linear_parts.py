"""t_aa79af1e: ``comment_parts: true``, a card's comments past what one Linear issue takes go to sub-issues. Synthetic,
offline, the fake provider only, with its limits on. Most tests lower our cap, so a few comments already need a part; the
slow ones run at the real numbers."""
from __future__ import annotations

import contextlib
import json
import sqlite3
import sys

import pytest

from hermes_cli import kanban_db as kb, kanban_linear_checkpoint as cp, kanban_linear_comment_index as ci
from hermes_cli import kanban_linear_mask as km, kanban_linear_out as lo, kanban_linear_part_wire as pw
from hermes_cli import kanban_linear_drift as drift, kanban_linear_parts as pt
from hermes_cli import kanban_linear_transport as lt, linear_client as lc
from tests.hermes_cli import linear_fake as lf
from tests.hermes_cli.test_kanban_linear_comment_attribution import ATTR
from tests.hermes_cli.test_kanban_linear_comment_index import MIXED, _seed
from tests.hermes_cli.test_kanban_linear_large_enrollment import DEFERRED, _configured
from tests.hermes_cli.test_kanban_linear_split_index import CHECKPOINT, HOT, SPLIT, _cold, _expected
from tests.hermes_cli.test_kanban_linear_transport import NS
from tests.hermes_cli.test_kanban_linear_w5 import cli

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="fcntl board sync lock")
PARTS = "        comment_parts: true\n"
MASKS = "        withheld_texts: true\n        masked_texts: true\n"
DRIFT = "        drift_check: true\n"
CAP = 5


class Killed(BaseException):
    """The process dies here."""


@pytest.fixture
def clock(monkeypatch):
    return lf.Clock.install(monkeypatch)


@pytest.fixture
def small(monkeypatch, clock):
    monkeypatch.setattr(lo, "SPLIT_MAX_COMMENTS", CAP)
    return clock


def _board(tmp_path, monkeypatch, counts, *, extra=ATTR + CHECKPOINT + PARTS):
    conn, fake = _configured(tmp_path, monkeypatch, extra=DEFERRED + SPLIT + extra)
    with contextlib.closing(conn):
        _seed(conn, counts, authors=tuple(MIXED[:7]), body_first="alpha")
        with kb.write_txn(conn):   # every text its own, so a comment in the wrong place shows
            conn.execute("UPDATE task_comments SET body = 'alpha comment ' || (id % 1000000)")
    return fake


def _switch(on):
    cfg = kb.kanban_home() / "config.yaml"
    cfg.write_text(cfg.read_text().replace(PARTS, "") + (PARTS if on else ""))


def _add(n, card=HOT):
    with contextlib.closing(kb.connect()) as conn:
        return [kb.add_comment(conn, card, "lane-a", f"late {i}") for i in range(n)]


def _sql(query, *args):
    with contextlib.closing(kb.connect()) as conn:
        return [tuple(r) for r in conn.execute(query, args)]


def _parts(fake, card=HOT):
    """``{part: issue}`` as the provider has them, read without the transport. Part 1 is the card's own issue."""
    root = f"{lt.URL_ROOT}{NS}/{card}"
    found = {}
    for issue in fake.issues.values():
        for url in issue["attachments"]:
            if url == root:
                found[1] = issue
            elif url.startswith(f"{root}/part-"):
                assert int(url.rpartition("-")[2]) not in found
                found[int(url.rpartition("-")[2])] = issue
    return found


def _ours(fake, issue):
    """The kanban comments on an issue: this app's, without the one that links to the next part."""
    return [c for c in fake._comments_of(issue["id"]) if c["user"] == lf.ME and not c["body"].startswith("The next comments")]


def _pointers(fake):
    return [c for c in fake.comments.values() if c["body"].startswith("The next comments of this card are in part ")]


def _complete(fake, sizes, card=HOT):
    """Every comment of the card is in Linear once, in parts of these sizes, and each record says so."""
    parts = _parts(fake, card)
    assert {n: len(_ours(fake, issue)) for n, issue in parts.items()} == sizes
    want, got = _expected(card), {}
    for n, issue in parts.items():
        if n == 1:
            continue
        (record,) = issue["attachments"].values()
        meta = record["metadata"]
        assert (meta["schema"], meta["task_id"], meta["part"]) == (pw.PART_SCHEMA, card, n)
        index = ci.decode(meta["comments"], max_labels=ci.MAX_ENTRIES)
        assert {e["id"] for e in index.values()} == {c["id"] for c in _ours(fake, issue)}
        got |= index
        assert issue["parent"] == parts[1]["id"] and issue["state"] == "state-done" and issue["priority"] == 0
        assert issue["title"] == f"{card} · comments, part {n}" and "alpha" not in issue["title"] + issue["description"]
    assert {k: want[k] for k in got} == got and len(want) == sum(sizes.values())
    record = parts[1]["attachments"][f"{lt.URL_ROOT}{NS}/{card}"]["metadata"]
    assert record.get("parts", {}) == {str(n): i["id"] for n, i in parts.items() if n > 1}
    local = {str(k): body for k, body in _sql("SELECT id, body FROM task_comments WHERE task_id = ?", card)}
    assert {k: fake.comments[e["id"]]["body"] for k, e in want.items()} == {k: local[k] for k in want}


def _shown(view):
    return {c["id"]: (c["body"], c["author"], c["created_at"]) for c in view["comments"]}


def _delete(fake, *issues):
    """Deleted for good, with the comments on it."""
    for iid in [i["id"] for i in issues]:
        del fake.issues[iid]
        fake.comments = {k: c for k, c in fake.comments.items() if c["issue"] != iid}


def _local(card=HOT):
    return {k: (body, author, at) for k, body, author, at in _sql(
        "SELECT id, body, author, created_at FROM task_comments WHERE task_id = ?", card)}


# --- the whole way ------------------------------------------------------------------------------------------------
def test_comments_past_the_cap_go_to_parts_and_come_back(tmp_path, monkeypatch, all_assignees_spawnable, small):
    fake = _board(tmp_path, monkeypatch, [12, 2])
    step = cli("linear-sync")
    assert step["exit"] == 0 and "checkpoint: confirmed" in step["stdout"] and "past the cap" not in step["stdout"], step
    _complete(fake, {1: 5, 2: 5, 3: 2})
    assert sorted(c["issue"] for c in _pointers(fake)) == sorted(_parts(fake)[n]["id"] for n in (1, 2))
    start = len(fake.requests)
    idle = cli("linear-sync")
    assert idle["exit"] == 0 and "checkpoint: confirmed" in idle["stdout"], idle
    assert {op for op, _ in fake.requests[start:]} <= {"Viewer", "Issues", "Comments", "TeamSettings"}
    rebuilt, (view,), (text,) = _cold(tmp_path, monkeypatch, HOT)
    assert "staged=2 comments=14" in rebuilt["stdout"] and "matched-to-checkpoint" in rebuilt["stdout"], rebuilt
    assert _shown(view) == _local() and "past the per-card cap" not in text


def test_a_part_leaves_no_receipt_of_its_create(tmp_path, monkeypatch, all_assignees_spawnable, small):
    """Linear answers a create with every field asked for. Only the confirm of a card would clear such a receipt."""
    fake = _board(tmp_path, monkeypatch, [8])

    def whole(iid):
        i = fake.issues[iid]
        return {"id": iid, "title": i["title"], "description": i["description"], "priority": i["priority"],
                "state": {"name": i["state"].removeprefix("state-").capitalize()}, "team": {"id": i["team"]}}
    monkeypatch.setattr(fake, "_stored", whole)
    seen, drop = [], lo._drop_issue_ack
    monkeypatch.setattr(lo, "_drop_issue_ack", lambda conn, iid: (seen.append(lo.issue_ack(conn, iid)), drop(conn, iid)))
    assert cli("linear-sync")["exit"] == 0
    _complete(fake, {1: 5, 2: 3})
    assert any(seen) and not _sql("SELECT 1 FROM kanban_linear_out_issue_ack")   # the card had one


@pytest.mark.parametrize("free, pointers", [(9, 0), (10, 1)])
def test_a_pointer_needs_ten_free_places(tmp_path, monkeypatch, all_assignees_spawnable, small, free, pointers):
    monkeypatch.setattr(pt, "LINEAR_LIMIT", CAP + 2 + free)
    fake = _board(tmp_path, monkeypatch, [5])
    assert cli("linear-sync")["exit"] == 0
    for n in range(2):
        fake.person_comment(_parts(fake)[1]["id"], f"00000000-0000-4000-8000-{n:012x}", "a person's note")
    _add(1)
    for _ in range(2):
        assert cli("linear-sync")["exit"] == 0
    assert len(_parts(fake)) == 2 and len(_pointers(fake)) == pointers


def test_a_part_fills_up_before_the_next_one_starts(tmp_path, monkeypatch, all_assignees_spawnable, small):
    fake = _board(tmp_path, monkeypatch, [4])
    for total, sizes in ((4, {1: 4}), (5, {1: 5}), (6, {1: 5, 2: 1}), (10, {1: 5, 2: 5}), (11, {1: 5, 2: 5, 3: 1})):
        _add(total - len(_local()))
        step = cli("linear-sync")
        assert step["exit"] == 0 and "checkpoint: confirmed" in step["stdout"], step
        _complete(fake, sizes)
        with contextlib.closing(kb.connect()) as conn:
            assert lo.card_state(conn, HOT) == lo.CONFIRMED and lo.linear_gate(conn).claim_refusal(conn, HOT) is None


@pytest.mark.slow_test(600, reason="2,592 comments on one card, 100 a run through the real CLI, and a rebuild")
def test_2592_comments_at_the_real_bounds(tmp_path, monkeypatch, all_assignees_spawnable, clock):
    fake = _board(tmp_path, monkeypatch, [2_592])
    step, runs = clock.sync(cli)
    assert step["exit"] == 0 and "checkpoint: confirmed" in step["stdout"] and "past the cap" not in step["stdout"], step
    _complete(fake, {1: 1_900, 2: 692})
    assert runs == 26 and fake.refused_comments == {"cap": 0, "rate": 0} and len(_pointers(fake)) == 1
    assert max(size for _, size in fake.wire) <= lt.LARGE_REQUEST_BYTES
    rebuilt, (view,), (text,) = _cold(tmp_path, monkeypatch, HOT)
    assert "comments=2592" in rebuilt["stdout"] and "matched-to-checkpoint" in rebuilt["stdout"], rebuilt
    assert _shown(view) == _local() and "past the per-card cap" not in text + rebuilt["stdout"]


@pytest.mark.slow_test(600, reason="the default board's 2,592-comment card, enrolled twice through the real CLI")
def test_a_board_with_more_ids_than_places_is_enrolled_again(tmp_path, monkeypatch, all_assignees_spawnable, clock):
    """t_4e6d8eba as it was left: 2,050 comments have an id, 1,999 of them are in Linear."""
    fake = _board(tmp_path, monkeypatch, [2_592], extra=ATTR + CHECKPOINT)
    with monkeypatch.context() as m:
        m.setattr(lo, "SPLIT_MAX_COMMENTS", 1_999)
        m.setattr(lo, "NEW_COMMENTS_PER_RUN", 1_999)
        m.setattr(fake, "comment_rate", None)
        assert cli("linear-sync")["exit"] == 0
        with contextlib.closing(kb.connect()) as conn:
            enrollment = lo.cap.enrollment(conn).enrollment_id
            for key in sorted(lo.comments_past_cap(conn)[HOT], key=int)[:51]:
                lo._remote_id(conn, enrollment, "comment", key, HOT)
        gone = cli("linear-unenrol", "--name", HOT)
        assert gone["exit"] == 0, gone
    first = set(fake.comments)
    assert len(first) == 1_999 and _sql("SELECT COUNT(*) FROM kanban_linear_out_sent WHERE kind = 'comment'") == [(2_050,)]
    _switch(True)
    step, _ = clock.sync(cli)
    assert step["exit"] == 0 and "checkpoint: confirmed" in step["stdout"] and "past the cap" not in step["stdout"], step
    parts = _parts(fake)
    assert {n: len(_ours(fake, i)) for n, i in parts.items()} == {1: 1_999, 2: 593} and not _pointers(fake)
    assert first < set(fake.comments) and {c["id"] for c in fake._comments_of(parts[1]["id"])} == first
    assert sorted(c["body"] for c in fake.comments.values()) == sorted(body for body, _, _ in _local().values())
    assert fake.refused_comments == {"cap": 0, "rate": 0}


def test_ids_past_the_cap_go_to_a_part_in_the_sync_that_gives_them_back(tmp_path, monkeypatch, all_assignees_spawnable, small):
    """The same with no comment that has no id yet: only giving the ids back shows that the card needs a part."""
    fake = _board(tmp_path, monkeypatch, [9], extra=ATTR + CHECKPOINT)
    with monkeypatch.context() as m:
        m.setattr(lo, "SPLIT_MAX_COMMENTS", 7)
        assert cli("linear-sync")["exit"] == 0
        with contextlib.closing(kb.connect()) as conn:
            enrollment = lo.cap.enrollment(conn).enrollment_id
            for key in sorted(lo.comments_past_cap(conn)[HOT], key=int):
                lo._remote_id(conn, enrollment, "comment", key, HOT)
        assert cli("linear-unenrol", "--name", HOT)["exit"] == 0
    first = set(fake.comments)
    assert len(first) == 7 and _sql("SELECT COUNT(*) FROM kanban_linear_out_sent WHERE kind = 'comment'") == [(9,)]
    _switch(True)
    step = cli("linear-sync")
    assert step["exit"] == 0 and "checkpoint: confirmed" in step["stdout"] and "past the cap" not in step["stdout"], step
    _complete(fake, {1: 7, 2: 2})
    assert {c["id"] for c in _ours(fake, _parts(fake)[1])} == first


# --- a process killed after any step ------------------------------------------------------------------------------
def _kill_after(monkeypatch, fake, n):
    """The process dies once the ``n``-th thing of the run is done: a reservation, a write that Linear applied, or an
    answered request. False when the run had fewer."""
    left, wrapped = [n], []

    def count(real):
        def call(*args, **kwargs):
            got = real(*args, **kwargs)
            left[0] -= 1
            if left[0] == 0:
                raise Killed
            return got
        return call

    for op in ("_IssueCreate", "_AttachmentCreate", "_CommentCreate", "post"):
        wrapped.append((fake, op, count(getattr(fake, op))))
    wrapped.append((lo, "_remote_id", count(lo._remote_id)))
    with monkeypatch.context() as m:
        for owner, name, new in wrapped:
            m.setattr(owner, name, new)
        try:
            step = cli("linear-sync")
        except Killed:
            return True
    assert step["exit"] == 0, step
    return False


def test_a_run_killed_after_any_step_is_finished_by_the_next(tmp_path, monkeypatch, all_assignees_spawnable, small):
    """From a card with its first part full, to its second part."""
    fake = _board(tmp_path, monkeypatch, [5])
    fake.comment_rate = None
    assert cli("linear-sync")["exit"] == 0
    db, killed, n = kb.kanban_db_path(), 0, 0
    before = json.dumps([fake.issues, fake.comments])

    def snapshot(src, dst):
        with contextlib.closing(sqlite3.connect(src)) as a, contextlib.closing(sqlite3.connect(dst)) as b:
            a.backup(b)

    witness = cp._path(db)
    _add(3)
    keep, held = tmp_path / "keep.db", witness.read_bytes()
    snapshot(db, keep)
    while True:
        n += 1
        fake.issues, fake.comments = json.loads(before)
        snapshot(keep, db)
        witness.write_bytes(held)
        if not _kill_after(monkeypatch, fake, n):
            break
        killed += 1
        for _ in range(3):
            step = cli("linear-sync")
            if step["exit"] == 0:
                break
        assert step["exit"] == 0 and "checkpoint: confirmed" in step["stdout"], (n, step)
        _complete(fake, {1: 5, 2: 3})
        assert len(fake.issues) == 2 and len(fake.comments) == 9 and len(_pointers(fake)) == 1, n
    _complete(fake, {1: 5, 2: 3})
    assert killed >= 12


@pytest.mark.parametrize("op", ["IssueCreate", "AttachmentCreate", "CommentCreate"])
def test_a_lost_reply_makes_nothing_twice(tmp_path, monkeypatch, all_assignees_spawnable, small, op):
    fake = _board(tmp_path, monkeypatch, [5])
    assert cli("linear-sync")["exit"] == 0
    _add(3)
    fake.lose.add(op)
    cli("linear-sync")
    for _ in range(2):
        step = cli("linear-sync")
    assert step["exit"] == 0 and "checkpoint: confirmed" in step["stdout"], step
    _complete(fake, {1: 5, 2: 3})
    assert len(fake.issues) == 2 and len(fake.comments) == 9


# --- people -------------------------------------------------------------------------------------------------------
def test_a_persons_comment_on_a_part_is_on_the_card_once(tmp_path, monkeypatch, all_assignees_spawnable, small):
    fake = _board(tmp_path, monkeypatch, [7])
    assert cli("linear-sync")["exit"] == 0
    second = _parts(fake)[2]["id"]
    fake.person_comment(second, "00000000-0000-4000-8000-000000000001", "from a person")
    fake.person_edit(second, title="renamed", description="rewritten", priority=1, state="state-todo")
    for _ in range(2):
        step = cli("linear-sync")
        assert step["exit"] == 0 and "checkpoint: confirmed" in step["stdout"], step
        assert _sql("SELECT author FROM task_comments WHERE body = 'from a person'") == [(f"linear:{lf.PERSON}",)]
    assert _sql("SELECT title, status, priority FROM tasks") == [("alpha card", "ready", 0)]
    assert len(_sql("SELECT 1 FROM tasks")) == 1 and fake.issues[second]["title"] == "renamed"
    rebuilt, (view,), _ = _cold(tmp_path, monkeypatch, HOT)
    assert "staged=1 comments=7" in rebuilt["stdout"], rebuilt
    assert view["recovery"]["unbound_comments"] == 2                          # the person's and the pointer


def test_a_pending_card_does_not_hold_the_comments_on_its_part(tmp_path, monkeypatch, all_assignees_spawnable, small):
    """A part has no field of the card, so there is no local edit it could overwrite."""
    fake = _board(tmp_path, monkeypatch, [7])
    assert cli("linear-sync")["exit"] == 0
    with contextlib.closing(kb.connect()) as conn:
        assert kb.edit_task(conn, HOT, title="alpha card, edited here")
    fake.person_comment(_parts(fake)[2]["id"], "00000000-0000-4000-8000-000000000001", "from a person")
    for _ in range(2):
        assert cli("linear-sync")["exit"] == 0
        assert len(_sql("SELECT 1 FROM task_comments WHERE body = 'from a person'")) == 1
    assert _parts(fake)[1]["title"] == "alpha card, edited here" and _sql("SELECT title FROM tasks") == [("alpha card, edited here",)]


def test_people_filled_the_issue_below_our_cap(tmp_path, monkeypatch, all_assignees_spawnable, small):
    """Linear says full before our count does: that part is marked, and the refused comments go on in the next."""
    monkeypatch.setattr(lo, "SPLIT_MAX_COMMENTS", 10)
    fake = _board(tmp_path, monkeypatch, [4])
    assert cli("linear-sync")["exit"] == 0
    first = _parts(fake)[1]["id"]
    for n in range(3):
        fake.person_comment(first, f"00000000-0000-4000-8000-{n:012x}", "a person's note")
    fake.issue_comments = 8
    _add(4)
    step = cli("linear-sync")
    assert step["exit"] == 0 and "checkpoint: confirmed" in step["stdout"], step
    _complete(fake, {1: 5, 2: 3})
    assert _sql("SELECT part, full FROM kanban_linear_out_parts ORDER BY part") == [(1, 1), (2, 0)] and not _pointers(fake)
    _add(1)
    assert cli("linear-sync")["exit"] == 0
    _complete(fake, {1: 5, 2: 4})


# --- when there may be no part ------------------------------------------------------------------------------------
def test_no_part_while_the_team_closes_parents(tmp_path, monkeypatch, all_assignees_spawnable, small):
    fake = _board(tmp_path, monkeypatch, [8])
    fake.auto_close_parents = True
    for _ in range(2):
        step = cli("linear-sync")
        assert step["exit"] == 0 and "checkpoint: confirmed" in step["stdout"], step
        assert f"{HOT} has 3 past the cap of 5 per card" in step["stdout"] and "autoCloseParentIssues" in step["stdout"]
        assert len(fake.issues) == 1 and len(fake.comments) == 5 and fake.issues[_parts(fake)[1]["id"]]["state"] == "state-ready"
    fake.auto_close_parents = False
    step = cli("linear-sync")
    assert step["exit"] == 0 and "past the cap" not in step["stdout"], step
    _complete(fake, {1: 5, 2: 3})


@pytest.mark.parametrize("on", [True, False])
def test_a_board_with_parts_is_warned_while_the_team_closes_parents(tmp_path, monkeypatch, all_assignees_spawnable, small, on):
    """Turned on after the parts were made, with ``comment_parts`` on or off."""
    fake = _board(tmp_path, monkeypatch, [7])
    assert "warning" not in cli("linear-sync")["stdout"]
    _switch(on)
    fake.auto_close_parents = True
    for _ in range(2):
        step = cli("linear-sync")
        assert step["exit"] == 0 and "checkpoint: confirmed" in step["stdout"], step
        assert step["stdout"].count("warning: 1 card(s) have comment parts") == 1
        assert step["stdout"].count("autoCloseParentIssues") == 1
    fake.auto_close_parents = False
    assert "warning" not in cli("linear-sync")["stdout"]


@pytest.mark.parametrize("value", [None, False])
def test_a_team_that_does_not_close_parents_gets_a_part(tmp_path, monkeypatch, all_assignees_spawnable, small, value):
    """t_bc772a9a: null, as Linear answers for a team in which nobody ever set it, is off."""
    fake = _board(tmp_path, monkeypatch, [8])
    fake.auto_close_parents = value
    assert fake._TeamSettings({"id": lf.TEAM}) == ({"team": {"id": lf.TEAM, "autoCloseParentIssues": value}}, None)
    step = cli("linear-sync")
    assert step["exit"] == 0 and "past the cap" not in step["stdout"], step
    _complete(fake, {1: 5, 2: 3})


NO_FIELD = "Cannot query field 'autoCloseParentIssues' on type 'Team'."


@pytest.mark.parametrize("reply, why", [
    (({"team": {"id": lf.TEAM}}, None), "the reply does not have it"),
    (({"team": {"id": lf.TEAM, "autoCloseParentIssues": "no"}}, None), "the reply does not have it"),
    (({"team": None}, None), "the reply has no team"),
    (({"team": None}, "Entity not found: Team"), "entity not found: team"),
    (({"team": {"id": lf.TEAM, "autoCloseParentIssues": None}}, NO_FIELD), NO_FIELD.lower()),
    (({"team": {"id": lf.TEAM, "autoCloseParentIssues": None}},
      {"message": "Forbidden", "extensions": {"code": "FORBIDDEN"}}), "TeamSettings: auth failed")])
def test_a_team_setting_that_cannot_be_read_makes_no_part_and_says_why(
        tmp_path, monkeypatch, all_assignees_spawnable, small, reply, why):
    fake = _board(tmp_path, monkeypatch, [8])
    with monkeypatch.context() as m:
        m.setattr(fake, "_TeamSettings", lambda v: reply)
        step = cli("linear-sync")
    assert step["exit"] == 0 and len(fake.issues) == 1, step
    assert f"; no new part for them: {pw.UNREADABLE}: {why}\n" in step["stdout"], step
    assert cli("linear-sync")["exit"] == 0
    _complete(fake, {1: 5, 2: 3})


def test_a_board_with_parts_is_not_warned_when_the_setting_cannot_be_read(tmp_path, monkeypatch, all_assignees_spawnable, small):
    fake = _board(tmp_path, monkeypatch, [7])
    assert cli("linear-sync")["exit"] == 0
    monkeypatch.setattr(fake, "_TeamSettings", lambda v: ({"team": None}, None))
    assert "warning" not in cli("linear-sync")["stdout"]


def test_switched_off_existing_parts_go_on_and_no_new_one_is_made(tmp_path, monkeypatch, all_assignees_spawnable, small):
    fake = _board(tmp_path, monkeypatch, [7])
    assert cli("linear-sync")["exit"] == 0
    _switch(False)
    _add(5)
    step = cli("linear-sync")
    assert step["exit"] == 0 and "checkpoint: confirmed" in step["stdout"], step
    assert f"{HOT} has 2 past the cap of 5 per card" in step["stdout"] and pt.OFF in step["stdout"]
    parts = _parts(fake)
    assert {n: len(_ours(fake, i)) for n, i in parts.items()} == {1: 5, 2: 5}
    fake.person_comment(parts[2]["id"], "00000000-0000-4000-8000-000000000001", "from a person")
    assert cli("linear-sync")["exit"] == 0 and _sql("SELECT 1 FROM task_comments WHERE body = 'from a person'")
    rebuilt, _, _ = _cold(tmp_path, monkeypatch)
    assert "staged=1 comments=10" in rebuilt["stdout"], rebuilt


@pytest.mark.parametrize("profile", ["large", "compact", None])
def test_the_switch_needs_the_split_index(tmp_path, monkeypatch, all_assignees_spawnable, profile):
    extra = DEFERRED + (SPLIT.replace("split", profile) if profile else "") + PARTS
    conn, fake = _configured(tmp_path, monkeypatch, extra=extra)
    conn.close()
    step = cli("linear-sync")
    assert step["exit"] == 2 and "comment_parts requires enrollment_profile: split" in step["stderr"] and not fake.requests


def test_a_board_that_needs_no_part_sends_the_same_with_the_switch_on(tmp_path, monkeypatch, all_assignees_spawnable, small):
    """And has none of the tables. That the switch off is byte for byte the code before this was checked against it."""
    sent = {}
    for on in (False, True):
        (tmp_path / str(on)).mkdir()
        with monkeypatch.context() as m:
            fake = _board(tmp_path / str(on), m, [5, 3], extra=ATTR + CHECKPOINT + (PARTS if on else ""))
            assert cli("linear-sync")["exit"] == 0
            _add(1, "t_00000001")
            assert cli("linear-sync")["exit"] == 0
            sent[on] = fake.http
            assert not _sql("SELECT 1 FROM sqlite_master WHERE name IN (?, ?, ?)", *pt.TABLES)
    assert sent[True] == sent[False]


def test_a_dry_run_plans_the_part_and_sends_nothing(tmp_path, monkeypatch, all_assignees_spawnable, small):
    fake = _board(tmp_path, monkeypatch, [8])
    before = kb.kanban_db_path().read_bytes()
    dry = cli("linear-sync", "--dry-run")
    assert dry["exit"] == 0 and "cards=1 comments=8 links=0" in dry["stdout"] and "past the cap" not in dry["stdout"], dry
    assert not fake.issues and not fake.comments and kb.kanban_db_path().read_bytes() == before


# --- a part that is gone ------------------------------------------------------------------------------------------
@pytest.mark.parametrize("checkpoint", [True, False])
def test_a_missing_part_refuses_the_rebuild_by_name(tmp_path, monkeypatch, all_assignees_spawnable, small, checkpoint):
    fake = _board(tmp_path, monkeypatch, [12], extra=ATTR + (CHECKPOINT if checkpoint else "") + PARTS)
    assert cli("linear-sync")["exit"] == 0
    _complete(fake, {1: 5, 2: 5, 3: 2})
    gone = _parts(fake)[2]["id"]
    del fake.issues[gone]
    fake.comments = {k: c for k, c in fake.comments.items() if c["issue"] != gone}
    if not checkpoint:
        cp._path(kb.kanban_db_path()).write_bytes(b"")
        monkeypatch.setattr(cp, "read", lambda path: None)
    rebuilt, _, _ = _cold(tmp_path, monkeypatch)
    assert rebuilt["exit"] != 0 and f"card {HOT}: part 2 of its comments (issue {gone}) is missing" in (
        rebuilt["stdout"] + rebuilt["stderr"]), rebuilt


def test_a_removed_part_is_never_made_again_empty(tmp_path, monkeypatch, all_assignees_spawnable, small):
    fake = _board(tmp_path, monkeypatch, [7])
    assert cli("linear-sync")["exit"] == 0
    gone = _parts(fake)[2]["id"]
    del fake.issues[gone]
    fake.comments = {k: c for k, c in fake.comments.items() if c["issue"] != gone}
    _add(1)
    step = cli("linear-sync")
    assert step["exit"] == 3 and f"comment_part_missing:{HOT}/part-2" in step["stdout"] and len(fake.issues) == 1, step


@pytest.mark.parametrize("filled", [False, True], ids=["at our cap", "called full by Linear"])
@pytest.mark.parametrize("count, gone, sizes", [(7, (2,), {1: 5, 2: 3}), (11, (2,), {1: 5, 2: 5, 3: 2}),
                                                (11, (1, 2, 3), {1: 5, 2: 5, 3: 2})],
                         ids=["the last part", "a part between two", "every issue"])
def test_what_was_deleted_for_good_comes_back_with_a_new_enrolment(tmp_path, monkeypatch, all_assignees_spawnable, small,
                                                                    count, gone, sizes, filled):
    """The way out of ``comment_part_missing``: ``linear-unenrol --name <card>``, then ``linear-sync``."""
    fake = _board(tmp_path, monkeypatch, [count])
    assert cli("linear-sync")["exit"] == 0
    if filled:   # people had written there too
        with contextlib.closing(kb.connect()) as conn, kb.write_txn(conn):
            conn.execute(f"UPDATE {pt.PARTS} SET full = 1 WHERE part < ?", (len(sizes),))
            conn.execute(f"UPDATE {pt.PARTS} SET pointer = '' WHERE full = 1")
        fake.comments = {k: c for k, c in fake.comments.items() if c not in _pointers(fake)}
    parts = _parts(fake)
    for iid in [parts[n]["id"] for n in gone]:
        del fake.issues[iid]
        fake.comments = {k: c for k, c in fake.comments.items() if c["issue"] != iid}
    _add(1)
    if len(sizes) in gone:   # the new comment belongs where nothing is any more
        for _ in range(2):
            step = cli("linear-sync")
            assert step["exit"] == 3 and (len(gone) > 1 or f"comment_part_missing:{HOT}/part-2" in step["stdout"]), step
        assert cli("linear-unenrol")["exit"] == 2
    step = cli("linear-unenrol", "--name", HOT)
    assert step["exit"] == 0, step
    kept = set(fake.comments)
    step = cli("linear-sync")
    assert step["exit"] == 0 and "checkpoint: confirmed" in step["stdout"] and "past the cap" not in step["stdout"], step
    _complete(fake, sizes)
    links = [] if filled else [_parts(fake)[n]["id"] for n in sizes if n + 1 in sizes]
    assert kept <= set(fake.comments) and sorted(c["issue"] for c in _pointers(fake)) == sorted(links)
    rebuilt, (view,), _ = _cold(tmp_path, monkeypatch, HOT)
    assert "matched-to-checkpoint" in rebuilt["stdout"] and _shown(view) == _local(), rebuilt


def test_a_removed_record_of_a_part_is_never_made_again_empty(tmp_path, monkeypatch, all_assignees_spawnable, small):
    """The issue is there, its index is not: a new one would name the next comments only and hide the loss."""
    fake = _board(tmp_path, monkeypatch, [7])
    assert cli("linear-sync")["exit"] == 0
    second = _parts(fake)[2]
    second["attachments"].clear()
    _add(1)
    step = cli("linear-sync")
    assert step["exit"] == 3 and f"comment_part_missing:{HOT}/part-2" in step["stdout"], step
    assert not second["attachments"] and len(_ours(fake, second)) == 2


@pytest.mark.parametrize("trash", [True, False])
def test_a_part_in_the_trash_takes_no_comment(tmp_path, monkeypatch, all_assignees_spawnable, small, trash):
    """Linear deletes what is in the trash. One it only archived, as it does by itself with closed issues, goes on."""
    fake = _board(tmp_path, monkeypatch, [7])
    assert cli("linear-sync")["exit"] == 0
    second = _parts(fake)[2]
    assert fake._IssueArchive({"id": second["id"], "trash": trash})[1] is None
    _add(1)
    step = cli("linear-sync")
    assert (step["exit"] == 3 and f"comment_part_trashed:{HOT}/part-2" in step["stdout"]) if trash else step["exit"] == 0, step
    assert len(_ours(fake, second)) == (2 if trash else 3)
    if trash:   # a person restores it
        fake._IssueUnarchive({"id": second["id"]})
        assert cli("linear-sync")["exit"] == 0
        _complete(fake, {1: 5, 2: 3})


@pytest.mark.parametrize("last_first", [True, False])
def test_the_rebuild_joins_parts_in_any_order(tmp_path, monkeypatch, all_assignees_spawnable, small, last_first):
    fake = _board(tmp_path, monkeypatch, [12, 1])
    assert cli("linear-sync")["exit"] == 0
    order = sorted(fake.issues.values(), key=lambda i: "parent" in i, reverse=last_first)
    for issue in order:
        issue["updatedAt"] = fake._now()
    rebuilt, (view,), _ = _cold(tmp_path, monkeypatch, HOT)
    assert "staged=2 comments=13" in rebuilt["stdout"] and _shown(view) == _local(), rebuilt


def test_the_parts_of_an_excluded_card_are_skipped_with_it(tmp_path, monkeypatch, all_assignees_spawnable, small):
    fake = _board(tmp_path, monkeypatch, [12, 7])
    assert cli("linear-sync")["exit"] == 0
    _complete(fake, {1: 5, 2: 5, 3: 2})
    assert cli("linear-unenrol")["exit"] == 0                                 # an enrolment decides what is excluded
    with contextlib.closing(kb.connect()) as conn, kb.write_txn(conn):
        conn.execute("UPDATE tasks SET status = 'archived' WHERE id = ?", (HOT,))
    assert "checkpoint: unavailable" in cli("linear-sync")["stdout"]
    step = cli("linear-sync", "--checkpoint-bootstrap")
    assert step["exit"] == 0 and "excluded=1" in step["stdout"], step
    rebuilt, (view,), _ = _cold(tmp_path, monkeypatch, "t_00000001")
    assert "staged=1 comments=7" in rebuilt["stdout"] and "excluded=1" in rebuilt["stdout"], rebuilt
    assert _shown(view) == _local("t_00000001")


def test_an_excluded_card_gets_no_pointer(tmp_path, monkeypatch, all_assignees_spawnable, small):
    """One that was still due when the card left the board's scope: nothing is read or written on its issues."""
    fake = _board(tmp_path, monkeypatch, [7, 1])
    with monkeypatch.context() as m:
        m.setattr(pt, "pointers_due", lambda conn: [])
        assert cli("linear-sync")["exit"] == 0
    assert cli("linear-unenrol")["exit"] == 0
    with contextlib.closing(kb.connect()) as conn, kb.write_txn(conn):
        conn.execute("UPDATE tasks SET status = 'archived' WHERE id = ?", (HOT,))
    start = len(fake.requests)
    step = cli("linear-sync")
    assert "excluded=1" in step["stdout"], step
    assert not _pointers(fake) and "PartPointer" not in [op for op, _ in fake.requests[start:]]


def test_a_masked_comment_on_a_part_is_confirmed_and_comes_back(tmp_path, monkeypatch, all_assignees_spawnable, small):
    fake = _board(tmp_path, monkeypatch, [8], extra=ATTR + CHECKPOINT + PARTS + MASKS)
    value = "Zq8vTn3kLw5xRb7p"
    ((last,),) = _sql("SELECT max(id) FROM task_comments WHERE task_id = ?", HOT)
    with contextlib.closing(kb.connect()) as conn, kb.write_txn(conn):
        conn.execute("UPDATE task_comments SET body = ? WHERE id = ?", (f"moved\nDB_PASSWORD={value} was old\nok", last))
    step = cli("linear-sync")
    assert step["exit"] == 0 and "masked=1" in step["stdout"] and "checkpoint: confirmed" in step["stdout"], step
    masked = f"moved\n\n{km.MARK}"
    assert [c["body"] for c in _ours(fake, _parts(fake)[2])][-1] == masked and value not in fake.sent_text()
    with contextlib.closing(kb.connect()) as conn:
        assert pt.part_of(conn, str(last)) == 2 and lo.card_state(conn, HOT) == lo.CONFIRMED
    before = set(fake.comments)
    step = cli("linear-sync")
    assert step["exit"] == 0 and "checkpoint: confirmed" in step["stdout"] and set(fake.comments) == before, step
    rebuilt, (view,), _ = _cold(tmp_path, monkeypatch, HOT)
    want = {k: (masked if k == last else body, *rest) for k, (body, *rest) in _local().items()}
    assert "matched-to-checkpoint" in rebuilt["stdout"] and _shown(view) == want, rebuilt


# --- the drift check ----------------------------------------------------------------------------------------------
def _drift_board(tmp_path, monkeypatch, n):
    fake = _board(tmp_path, monkeypatch, [n], extra=ATTR + CHECKPOINT + PARTS + DRIFT)
    assert _quiet() and _quiet()
    return fake


def _run():
    lt._MEMO.clear()   # each run is a process of its own
    return cli("linear-sync")


def _quiet():
    step = _run()
    assert step["exit"] == 0 and "drift:" not in step["stdout"] and "checkpoint: confirmed" in step["stdout"], step
    return True


def test_a_comment_deleted_on_a_part_is_sent_there_again(tmp_path, monkeypatch, all_assignees_spawnable, small):
    fake = _drift_board(tmp_path, monkeypatch, 8)
    before = set(fake.comments)
    del fake.comments[_ours(fake, _parts(fake)[2])[0]["id"]]
    step = _run()
    assert step["exit"] == 3 and f"pending {HOT}: linear_comment_deleted" in step["stdout"], step
    assert "checkpoint: confirmed" in step["stdout"] and set(fake.comments) == before
    _complete(fake, {1: 5, 2: 3})
    assert _quiet()


def test_the_drift_check_finds_a_deleted_part_by_its_comments(tmp_path, monkeypatch, all_assignees_spawnable, small):
    fake = _drift_board(tmp_path, monkeypatch, 8)
    _delete(fake, _parts(fake)[2])
    for _ in range(2):   # named in every run until the operator acts, and never made again empty
        step = _run()
        assert step["exit"] == 3 and f"comment_part_missing:{HOT}/part-2" in step["stdout"], step
        assert "checkpoint: confirmed" not in step["stdout"] and set(_parts(fake)) == {1}
        assert "drift:" not in step["stdout"] and drift.COMMENT_DELETED not in step["stdout"], step   # not "sent again"
    names = [arg for key, _ in sorted(_local().items())[5:] for arg in ("--name", f"comment:{key}")]
    assert cli("linear-unenrol", *names)["exit"] == 0
    assert _quiet()
    _complete(fake, {1: 5, 2: 3})


def test_a_deleted_card_issue_is_made_again_and_keeps_its_parts(tmp_path, monkeypatch, all_assignees_spawnable, small):
    fake = _drift_board(tmp_path, monkeypatch, 8)
    before = set(fake.issues), {c["id"] for c in _ours(fake, _parts(fake)[2])}
    _delete(fake, _parts(fake)[1])
    step = _run()
    assert step["exit"] == 3 and f"pending {HOT}: linear_issue_deleted" in step["stdout"], step
    assert (set(fake.issues), {c["id"] for c in _ours(fake, _parts(fake)[2])}) == before
    _complete(fake, {1: 5, 2: 3})
    assert not _pointers(fake)   # the limit: the new issue's sub-issue list is the only way to part 2
    assert _quiet()


def _archived_comments_are_left_out(monkeypatch, fake):
    """Linear shows an archived comment to the drift check alone, and takes a create under its id. Assumed: not read live."""
    def without(real):
        def call(*args):
            kept, fake.comments = fake.comments, {k: c for k, c in fake.comments.items() if not c.get("archivedAt")}
            before = set(fake.comments)
            try:
                return real(*args)
            finally:
                fake.comments = {**kept, **{k: c for k, c in fake.comments.items() if k not in before}}
        return call
    for name in ("_comment_page", "_ReadBatch", "_Comment", "_CommentCreate"):
        monkeypatch.setattr(fake, name, without(getattr(fake, name)))


def _archived(fake, *comments):
    for comment in comments:
        fake.comments[comment["id"]]["archivedAt"] = "2026-01-01T00:00:00Z"


def _said(step):
    return [ln for ln in step["stdout"].splitlines() if ln.startswith(("pending ", "conflict ", "drift: "))]


PART_2 = f"conflict {HOT}: comment_part_archived:{HOT}/part-2"


@pytest.mark.parametrize("part", [1, 2])
def test_a_comment_archived_by_itself_is_sent_again_whatever_part_it_is_on(
        tmp_path, monkeypatch, all_assignees_spawnable, small, part):
    fake = _drift_board(tmp_path, monkeypatch, 8)
    _archived_comments_are_left_out(monkeypatch, fake)
    before = set(fake.comments)
    lost = _ours(fake, _parts(fake)[part])[0]
    _archived(fake, lost)
    step = _run()
    assert step["exit"] == 3 and f"pending {HOT}: {drift.COMMENT_DELETED}" in _said(step), step
    assert "checkpoint: confirmed" in step["stdout"] and set(fake.comments) == before
    assert not fake.comments[lost["id"]].get("archivedAt")
    _complete(fake, {1: 5, 2: 3})
    assert _quiet()
    rebuilt, (view,), _ = _cold(tmp_path, monkeypatch, HOT)
    assert "matched-to-checkpoint" in rebuilt["stdout"] and _shown(view) == _local(), rebuilt


@pytest.mark.parametrize("marked", [False, True], ids=["", "its comments too"])
@pytest.mark.parametrize("trash", [False, True], ids=["archived", "trashed"])
def test_an_archived_part_is_named_and_left_alone_until_it_is_restored(
        tmp_path, monkeypatch, all_assignees_spawnable, small, trash, marked):
    """Whether Linear marks the comments of an issue it archives is not known: they are never sent again for that."""
    fake = _drift_board(tmp_path, monkeypatch, 8)
    part = _parts(fake)[2]
    assert fake._IssueArchive({"id": part["id"], "trash": trash})[1] is None
    _archived(fake, *_ours(fake, part) * marked)
    before = json.dumps([fake.issues, fake.comments], sort_keys=True)
    for _ in range(2):
        start = len(fake.http)
        step = _run()
        assert step["exit"] == 3 and _said(step) == [PART_2, f"drift: {HOT}: {drift.SENTENCES[drift.PART_ARCHIVED]}"], step
        assert "checkpoint: confirmed" in step["stdout"] and fake.http[start:] == ["Viewer", "Issues", "TeamSettings"]
    assert json.dumps([fake.issues, fake.comments], sort_keys=True) == before
    assert f"HELD comment_part_archived:{HOT}/part-2: " in cli("list")["stdout"]
    with contextlib.closing(kb.connect()) as conn:   # its card goes on
        assert lo.drift_stop(conn, HOT) is None and lo.card_state(conn, HOT) == lo.CONFIRMED
    keep = fake.issues, fake.comments
    fake.issues, fake.comments = json.loads(before)
    fake._IssueUnarchive({"id": part["id"]})
    for comment in fake.comments.values():
        comment.pop("archivedAt", None)
    assert _quiet() and "HELD" not in cli("list")["stdout"]
    fake.issues, fake.comments = keep
    assert _run()["exit"] == 3
    rebuilt, (view,), _ = _cold(tmp_path, monkeypatch, HOT)
    assert "matched-to-checkpoint" in rebuilt["stdout"] and _shown(view) == _local(), rebuilt


@pytest.mark.parametrize("trash", [False, True], ids=["archived", "trashed"])
def test_a_comment_deleted_on_an_archived_part_is_said_to_be_sent_only_when_it_is(
        tmp_path, monkeypatch, all_assignees_spawnable, small, trash):
    fake = _drift_board(tmp_path, monkeypatch, 8)
    part = _parts(fake)[2]
    lost = _ours(fake, part)[0]["id"]
    del fake.comments[lost]
    assert fake._IssueArchive({"id": part["id"], "trash": trash})[1] is None
    step = _run()
    assert step["exit"] == 3 and PART_2 in _said(step), step
    again = f"pending {HOT}: {drift.COMMENT_DELETED}" in _said(step)
    assert again == (lost in fake.comments) == (not trash), step
    assert (f"comment_part_trashed:{HOT}/part-2" in step["stdout"]) == trash


def test_many_parts_are_asked_about_in_turns(tmp_path, monkeypatch, all_assignees_spawnable, small):
    monkeypatch.setattr(drift, "WINDOW", 8)   # two of the three further parts in a run
    fake = _drift_board(tmp_path, monkeypatch, 18)
    assert fake._IssueArchive({"id": _parts(fake)[4]["id"]})[1] is None
    start = len(fake.requests)
    said = [ln for _ in range(2) for ln in _said(_run())]
    assert said.count(f"conflict {HOT}: comment_part_archived:{HOT}/part-4") == 1, said
    asked = [v["driftIssues"] for op, v in fake.requests[start:] if op == "Issues"]
    assert all(len(ids) <= 8 for ids in asked) and {i["id"] for i in fake.issues.values()} <= {i for ids in asked for i in ids}


@pytest.mark.parametrize("off", [PARTS, DRIFT], ids=["comment_parts", "drift_check"])
def test_without_either_switch_a_part_is_not_asked_about(tmp_path, monkeypatch, all_assignees_spawnable, small, off):
    """On a board that has parts: one of the two switches was turned off after they were made."""
    fake = _drift_board(tmp_path, monkeypatch, 8)
    cfg = kb.kanban_home() / "config.yaml"
    cfg.write_text(cfg.read_text().replace(off, ""))
    part = _parts(fake)[2]
    _archived(fake, _ours(fake, part)[0])
    assert _quiet()
    assert fake._IssueArchive({"id": part["id"]})[1] is None
    start = len(fake.requests)
    assert _quiet()
    asked = [v.get("driftIssues", []) for op, v in fake.requests[start:] if op == "Issues"]
    assert asked == [[_parts(fake)[1]["id"]] if off == PARTS else []]
    assert not _sql("SELECT 1 FROM sqlite_master WHERE name LIKE 'kanban_linear_out_drift%'")


# --- the board's own rows -----------------------------------------------------------------------------------------
def test_the_parts_outlive_unenrol(tmp_path, monkeypatch, all_assignees_spawnable, small):
    fake = _board(tmp_path, monkeypatch, [7])
    assert cli("linear-sync")["exit"] == 0
    rows = [_sql(f"SELECT {what} FROM {t}") for what, t in (("card, part, remote_id", pt.PARTS), ("*", pt.PLACED))]
    step = cli("linear-unenrol")
    assert step["exit"] == 0 and rows == [
        _sql(f"SELECT {what} FROM {t}") for what, t in (("card, part, remote_id", pt.PARTS), ("*", pt.PLACED))], step
    _add(2)
    start = len(fake.requests)
    step = cli("linear-sync")
    assert step["exit"] == 0 and "checkpoint: confirmed" in step["stdout"], step
    _complete(fake, {1: 5, 2: 4})
    assert "IssueCreate" not in [op for op, _ in fake.requests[start:]]
    assert len(fake.issues) == 2 and len(fake.comments) == 10 and len(_pointers(fake)) == 1


def test_enrolled_again_with_the_switch_off_existing_parts_go_on(tmp_path, monkeypatch, all_assignees_spawnable, small):
    fake = _board(tmp_path, monkeypatch, [7])
    assert cli("linear-sync")["exit"] == 0 and cli("linear-unenrol")["exit"] == 0
    _switch(False)
    _add(2)
    steps = [cli("linear-sync") for _ in range(2)]
    assert steps[1]["exit"] == 0 and "checkpoint: confirmed" in steps[1]["stdout"], steps
    _complete(fake, {1: 5, 2: 4})


def test_enrolled_again_a_part_people_filled_is_found_full_again(tmp_path, monkeypatch, all_assignees_spawnable, small):
    monkeypatch.setattr(lo, "SPLIT_MAX_COMMENTS", 10)
    fake = _board(tmp_path, monkeypatch, [12])
    assert cli("linear-sync")["exit"] == 0
    second = _parts(fake)[2]["id"]
    for n in range(9):
        fake.person_comment(second, f"00000000-0000-4000-8000-{n:012x}", "a person's note")
    fake.issue_comments = 12                                                  # 11 on part 1 with its pointer, 11 here
    _add(3)
    step = cli("linear-sync")
    assert step["exit"] == 0, step
    _complete(fake, {1: 10, 2: 3, 3: 2})
    assert cli("linear-unenrol")["exit"] == 0
    _add(1)
    before = set(fake.comments)
    step = cli("linear-sync")
    assert step["exit"] == 0 and "checkpoint: confirmed" in step["stdout"], step
    _complete(fake, {1: 10, 2: 3, 3: 3})
    assert len(set(fake.comments) - before) == 1
    start = len(fake.requests)
    assert cli("linear-sync")["exit"] == 0 and "PartPointer" not in [op for op, _ in fake.requests[start:]]


def test_the_checkpoint_guards_the_part_tables(tmp_path, monkeypatch, all_assignees_spawnable, small):
    _board(tmp_path, monkeypatch, [7])
    assert cli("linear-sync")["exit"] == 0
    path = cp._path(kb.kanban_db_path())
    for sql in (f"UPDATE {pt.PLACED} SET part = 3", f"DELETE FROM {pt.PARTS}", f"UPDATE {pt.GATE} SET closed = 'x'"):
        assert cp.read(path)["state"] == "clean"
        held = path.read_bytes()
        with contextlib.closing(sqlite3.connect(kb.kanban_db_path())) as raw, pytest.raises(sqlite3.OperationalError):
            raw.execute(sql)                                                  # a writer that does not know the guard
        with contextlib.closing(kb.connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(sql)
            assert cp.read(path)["state"] == "pending"
            conn.execute("ROLLBACK")
        path.write_bytes(held)
    with contextlib.closing(kb.connect()) as conn:
        conn.execute("DROP TRIGGER kanban_checkpoint_kanban_linear_out_parts_insert")
        with pytest.raises(cp.CheckpointError, match="triggers missing"):
            cp._guard_intact(conn)


def test_an_attribution_upgrade_reaches_the_parts(tmp_path, monkeypatch, all_assignees_spawnable, small):
    fake = _board(tmp_path, monkeypatch, [12], extra=CHECKPOINT + PARTS)
    assert cli("linear-sync")["exit"] == 0
    cfg = kb.kanban_home() / "config.yaml"
    cfg.write_text(cfg.read_text() + ATTR)
    step = cli("linear-sync", "--attribution-upgrade")
    assert step["exit"] == 0 and "upgraded=12 already=0 refused=0" in step["stdout"], step
    _complete(fake, {1: 5, 2: 5, 3: 2})
    rebuilt, (view,), _ = _cold(tmp_path, monkeypatch, HOT)
    assert "matched-to-checkpoint" in rebuilt["stdout"] and _shown(view) == _local(), rebuilt


def test_a_part_goes_only_under_an_issue_of_ours(tmp_path, monkeypatch, all_assignees_spawnable, small):
    fake = _board(tmp_path, monkeypatch, [7])
    real = lt.LinearTransport._card_issue

    def not_owned(self, card):
        issue = real(self, card)
        self.owned.discard(issue["id"])
        return issue
    said, make = [], lt.LinearTransport._comment_issue

    def heard(self, card, key):
        try:
            return make(self, card, key)
        except lc.TeamPinViolation as exc:
            said.append(str(exc))
            raise
    with monkeypatch.context() as m:
        m.setattr(lt.LinearTransport, "_card_issue", not_owned)
        m.setattr(lt.LinearTransport, "_comment_issue", heard)
        with contextlib.suppress(lc.TeamPinViolation):
            cli("linear-sync")
    assert said and said[0] == "IssueCreate: refused (the parent is not an issue of ours)"   # before anything is queued
    assert not [i for i in fake.issues.values() if "parent" in i]
    for _ in range(2):
        step = cli("linear-sync")
    assert step["exit"] == 0, step
    _complete(fake, {1: 5, 2: 2})
