"""t_721ce4c3: ``checkpoint_as_of: true``, the recovery checkpoint of a board that is written all the time. It says what
Linear held at the end of a sync and names the cards with changes that were not in Linear by then. Synthetic, offline, the
fake provider only; every write on the board that matters here happens while a sync or a claim runs."""
from __future__ import annotations

import contextlib
import json
import shutil
import sqlite3
import sys
import threading
import time

import pytest

from hermes_cli import kanban_db as kb, kanban_linear_checkpoint as cp, kanban_linear_out as lo
from tests.hermes_cli.linear_busiest_card import _seed
from tests.hermes_cli.test_kanban_linear_large_enrollment import DEFERRED, _configured
from tests.hermes_cli.test_kanban_linear_split_index import CHECKPOINT, SPLIT, _cold
from tests.hermes_cli.test_kanban_linear_split_index import _board as _split_board
from tests.hermes_cli.test_kanban_linear_w5 import cli
from tests.waiting import wait_until

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="fcntl board sync lock")
A, B, C = "t_00000000", "t_00000001", "t_00000002"
SWITCH = "        checkpoint_as_of: true\n"
PLAIN_KEYS = {"version", "scope", "incarnation", "file", "generation", "state", "digest", "serial"}


@pytest.fixture
def fake(tmp_path, monkeypatch, all_assignees_spawnable):
    """Three cards in Linear, B with two comments, and a clean checkpoint."""
    fake = _split_board(tmp_path, monkeypatch, [1, 2, 0], extra=SWITCH + "        withheld_texts: true\n")
    first = cli("linear-sync")
    assert first["exit"] == 0 and "; not confirmed in Linear yet: 0 card(s); projected" in first["stdout"], first
    return fake


def _witness():
    return cp.read(cp._path(kb.kanban_db_path().resolve()))


def _do(verb, *args, **kwargs):
    with contextlib.closing(kb.connect()) as conn:
        return verb(conn, *args, **kwargs)


def _status(card, status):
    with contextlib.closing(kb.connect()) as conn, kb.write_txn(conn):
        conn.execute("UPDATE tasks SET status = ? WHERE id = ?", (status, card))


def _during_send(fake, monkeypatch, act):
    """``act`` once, right after the next write reached Linear."""
    real = fake._write_batch

    def once(query, v):
        monkeypatch.setattr(fake, "_write_batch", real)
        reply = real(query, v)
        act()
        return reply
    monkeypatch.setattr(fake, "_write_batch", once)


def _down(patch, fake):
    """Every poll fails from here on; sends and read-backs work."""
    def down(v):
        raise OSError("synthetic poll outage")
    patch.setattr(fake, "_Issues", down)


def _later(monkeypatch, seconds=3600):
    real = time.time
    monkeypatch.setattr(time, "time", lambda: real() + seconds)


def _receipts():
    return set(_do(lambda conn: [tuple(r) for r in conn.execute(f"SELECT kind, key FROM {cp.PROOF}")]))


def test_a_sync_under_writers_certifies_what_linear_holds_and_names_the_rest(fake, tmp_path, monkeypatch):
    new = []

    def writers():
        _status(A, "running")
        _do(kb.edit_task, A, title="alpha card, second edit")
        _do(kb.add_comment, B, "lane-a", "written during the sync")
        new.append(_do(kb.create_task, title="made during the sync"))
        _do(kb.link_tasks, C, B, kind="derived-from")
    _do(kb.edit_task, A, title="alpha card, first edit")
    _during_send(fake, monkeypatch, writers)
    before = int(time.time())
    step = cli("linear-sync")
    assert f"; not confirmed in Linear yet: 3 card(s) ({A}, {B}, {new[0]}); projected" in step["stdout"], step
    witness = _witness()
    assert witness["state"] == "clean" and before <= witness[cp.AS_OF]["at"] <= time.time()
    assert witness[cp.AS_OF]["cards"] == {A: [1, 0, 0], B: [0, 1, 1], new[0]: [1, 0, 0]}
    assert witness[cp.AS_OF]["unread"] == {"cards": [], "comments": [], "links": []}

    _status(C, "running")                                                     # after the sync: named by nobody
    assert _witness() == witness
    rebuilt, (a, b, c), (text, *_) = _cold(tmp_path, monkeypatch, A, B, C)
    out = rebuilt["stdout"]
    assert rebuilt["exit"] == 0 and "staged=3 comments=3" in out and "matched-to-checkpoint" not in out, rebuilt
    at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(witness[cp.AS_OF]["at"]))
    assert out.splitlines()[1:] == [
        f"NOT the complete board. This is what Linear held at {at}, when it was last read, and what was sent to it since. "
        f"Everything else written on the board after {at} is not in Linear and not in this rebuild.",
        "3 card(s) had changes that Linear had not confirmed yet; they are missing here:",
        f"  {A}: its title, text, status or priority",
        f"  {B}: 1 comment(s), 1 link(s)",
        f"  {new[0]}: the whole card (Linear does not have it)"]
    assert a["task"]["title"] == "alpha card, first edit" and a["recovery"]["record"]["status"] == "ready"
    assert [c["body"] for c in b["comments"]] == ["alpha comment"] * 2 and b["parents"] == []
    assert [v["recovery"][cp.AS_OF]["missing"] for v in (a, b, c)] == [
        {"card": True, "comments": 0, "links": 0}, {"card": False, "comments": 1, "links": 1},
        {"card": False, "comments": 0, "links": 0}]
    assert a["recovery"][cp.AS_OF]["at"] == at and f"As of {at}" in text and "Newer already then, not recovered: the card" in text

    done = cli("linear-sync")                                                 # nobody writes: the next one has it all
    assert done["exit"] == 0 and "; not confirmed in Linear yet: 0 card(s); projected" in done["stdout"], done
    shutil.rmtree(tmp_path / "blank")
    rebuilt, (a, b, _), _ = _cold(tmp_path, monkeypatch, A, B, new[0])
    assert "staged=4 comments=4" in rebuilt["stdout"] and "No card had a change" in rebuilt["stdout"], rebuilt
    assert "NOT the complete board" in rebuilt["stdout"]
    assert a["task"]["title"] == "alpha card, second edit" and b["parents"] == [C] and len(b["comments"]) == 3


def test_a_local_write_leaves_the_witness_a_send_does_not(fake, tmp_path, monkeypatch):
    clean = _witness()
    _do(kb.edit_task, A, title="alpha card, edited")
    _do(kb.add_comment, A, "lane-a", "one more")
    assert _witness() == clean
    seen = []
    _during_send(fake, monkeypatch, lambda: seen.append(_witness()["state"]))
    assert cli("claim", A)["exit"] == 0                                       # the claim door sends A's changes first
    assert seen == ["pending"] and _witness()["state"] == "pending"           # the next sync certifies, no claim does
    assert cli("linear-sync")["exit"] == 0
    after = _witness()
    assert after["state"] == "clean" and after["generation"] > clean["generation"] and after[cp.AS_OF]["cards"] == {}
    rebuilt, (shown,), _ = _cold(tmp_path, monkeypatch, A)
    assert rebuilt["exit"] == 0 and shown["task"]["title"] == "alpha card, edited" and len(shown["comments"]) == 2


def test_a_run_that_dies_while_it_sends_leaves_no_checkpoint(fake, tmp_path, monkeypatch):
    def die():
        raise KeyboardInterrupt
    _do(kb.edit_task, A, title="alpha card, edited")
    _during_send(fake, monkeypatch, die)
    with pytest.raises(KeyboardInterrupt):
        cli("linear-sync")
    assert _witness()["state"] == "pending" and not {("card", A), ("record", A)} & _receipts()
    rebuilt, _, _ = _cold(tmp_path, monkeypatch)
    assert rebuilt["exit"] == 3 and "checkpoint is pending" in rebuilt["stderr"], rebuilt
    assert "checkpoint: confirmed" in cli("linear-sync")["stdout"]


def test_an_edit_of_unknown_outcome_is_not_certified_until_it_is_read_back(fake, monkeypatch):
    """The write landed, its reply and every read after it were lost: Linear holds neither for certain."""
    _do(kb.edit_task, A, title="alpha card, edited")
    fake.lose.add("WriteBatch")
    real = fake._write_batch

    def lost(query, v):
        fake.fail_readback = True
        return real(query, v)
    monkeypatch.setattr(fake, "_write_batch", lost)
    step = cli("linear-sync")
    assert f"checkpoint: unavailable: card {A}: no exact read-back" in step["stdout"], step
    assert _witness()["state"] == "pending"
    fake.fail_readback = False
    assert "checkpoint: confirmed" in cli("linear-sync")["stdout"] and _witness()["state"] == "clean"


def test_an_edit_linear_refuses_keeps_the_card_as_it_was(fake, tmp_path, monkeypatch):
    fake.atomic = True
    _do(kb.edit_task, A, title="alpha card, edited")
    fake.fail_alias = {"IssueUpdate": "synthetic refusal"}
    step = cli("linear-sync")
    assert step["exit"] == 3 and f"not confirmed in Linear yet: 1 card(s) ({A})" in step["stdout"], step
    rebuilt, (shown,), _ = _cold(tmp_path, monkeypatch, A)
    assert rebuilt["exit"] == 0 and shown["task"]["title"] == "alpha card", rebuilt


def test_what_may_have_landed_with_no_proof_is_named_and_left_out(fake, tmp_path, monkeypatch):
    """A new card, a comment and a link whose creates landed while every read-back failed."""
    with contextlib.closing(kb.connect()) as conn:
        new = kb.create_task(conn, title="new card")
        kb.link_tasks(conn, new, C, kind="derived-from")
        cid = kb.add_comment(conn, B, "lane-a", "new note")
    real = fake._write_batch

    def blind(query, v):
        fake.fail_readback = True
        return real(query, v)
    monkeypatch.setattr(fake, "_write_batch", blind)
    step = cli("linear-sync")
    assert f"not confirmed in Linear yet: 3 card(s) ({B}, {C}, {new})" in step["stdout"], step
    assert _witness()[cp.AS_OF]["unread"] == {"cards": [new], "comments": [cid], "links": [f"{new}>{C}"]}
    assert len(fake.issues) == 4
    fake.fail_readback = False
    rebuilt, (b, c), _ = _cold(tmp_path, monkeypatch, B, C)
    assert rebuilt["exit"] == 0 and "staged=3" in rebuilt["stdout"], rebuilt
    assert f"  {new}: the whole card (no read-back says whether Linear has it)" in rebuilt["stdout"]
    assert len(b["comments"]) == 2 and c["parents"] == []


def test_a_link_to_a_card_linear_does_not_have_is_named(fake, tmp_path, monkeypatch):
    """The link lives in its child's record, so it can be in Linear before its parent is."""
    with contextlib.closing(kb.connect()) as conn:
        parent = kb.create_task(conn, title="alpha parent", body="\x01" * 62_000)   # too large for one request
        kb.link_tasks(conn, parent, C, kind="derived-from")
    step = cli("linear-sync")
    assert "request_bytes_exceeded" in step["stdout"] and "checkpoint: confirmed" in step["stdout"], step
    assert _witness()[cp.AS_OF]["unread"] == {"cards": [parent], "comments": [], "links": [f"{parent}>{C}"]}
    rebuilt, (shown,), _ = _cold(tmp_path, monkeypatch, C)
    assert rebuilt["exit"] == 0 and shown["parents"] == [], rebuilt
    assert f"  {C}: 1 link(s)" in rebuilt["stdout"]                           # confirmed, and still not in the rebuild
    assert shown["recovery"][cp.AS_OF]["missing"] == {"card": False, "comments": 0, "links": 1}


def test_a_failed_poll_moves_no_checkpoint(fake, monkeypatch):
    """What a person changed in Linear is then unread, so the old receipts get no later time: not from that sync, and
    not from a claim after it."""
    clean = _witness()
    with monkeypatch.context() as m:
        _down(m, fake)
        step = cli("linear-sync")
        assert step["exit"] == 3 and "poll: failed" in step["stdout"] and "checkpoint:" not in step["stdout"], step
        assert _witness() == clean                                            # nothing was sent: the last one stands
        _do(kb.edit_task, A, title="alpha card, edited")
        step = cli("linear-sync")
        assert "checkpoint:" not in step["stdout"] and _witness()["state"] == "pending", step
    _do(kb.edit_task, B, title="alpha card, edited")
    assert cli("claim", B)["exit"] == 0 and _witness()["state"] == "pending"
    assert cli("linear-sync")["exit"] == 0 and _witness()["state"] == "clean"


def test_a_claim_after_a_failed_poll_certifies_nothing(fake, monkeypatch):
    """Prism 571d91620e69: nobody read what the person changed, so B's receipts are new and no time is theirs."""
    clean = _witness()
    _later(monkeypatch)
    fake.person_edit(next(i for i in fake.issues if fake.issues[i]["description"] == "alpha"), title="a person's")
    with monkeypatch.context() as m:
        _down(m, fake)
        assert "poll: failed" in cli("linear-sync")["stdout"] and _witness() == clean
    _do(kb.edit_task, B, title="alpha card, edited")
    assert cli("claim", B)["exit"] == 0 and _witness()["state"] == "pending"
    began = int(time.time())
    assert cli("linear-sync")["exit"] == 0                                    # this one reads it
    assert _witness()["state"] == "clean" and _witness()[cp.AS_OF]["at"] >= began


@pytest.mark.parametrize("sends", [False, True])
def test_a_refusal_after_a_failed_poll_ends_the_checkpoint_and_dates_none(fake, monkeypatch, sends):
    """Prism 4d635badcf56: a refused text and a card a rebuild would refuse both reach the publication of a sync that read
    nothing. The second is gone again by then, so nothing but the missing poll stops a new time."""
    clean = _witness()
    _later(monkeypatch)
    _do(kb.add_comment, A, "lane-a", "c" * 62_617)
    if sends:
        _do(kb.edit_task, C, title="alpha card, edited")
    real, seen = lo.unrecoverable_cards, []
    monkeypatch.setattr(lo, "unrecoverable_cards", lambda conn: real(conn) if seen else seen.append(1) or ["t_x"])
    with monkeypatch.context() as m:
        _down(m, fake)
        step = cli("linear-sync")
    assert step["exit"] == 3 and seen and "checkpoint: unavailable: no successful poll" in step["stdout"], step
    assert _witness()["state"] == "pending" if sends else _witness() == clean
    began = int(time.time())
    step = cli("linear-sync")
    assert "checkpoint: confirmed" in step["stdout"] and "withheld_texts=1" in step["stdout"], step
    assert _witness()[cp.AS_OF]["at"] >= began


def test_the_time_is_that_of_the_poll_not_of_the_end_of_the_sync(fake, monkeypatch):
    """A person may write in Linear while the sync sends: after its poll, so unread."""
    _do(kb.edit_task, A, title="alpha card, edited")
    _during_send(fake, monkeypatch, lambda: _later(monkeypatch))
    before = int(time.time())
    assert "checkpoint: confirmed" in cli("linear-sync")["stdout"]
    assert before <= _witness()[cp.AS_OF]["at"] < before + 1800


def test_an_attribution_upgrade_keeps_the_time_and_a_bootstrap_takes_that_of_its_read(fake, monkeypatch):
    clean = _witness()
    _later(monkeypatch)
    step = cli("linear-sync", "--attribution-upgrade")
    assert step["exit"] == 0 and _witness()[cp.AS_OF]["at"] == clean[cp.AS_OF]["at"], step
    _do(cp.invalidate)
    step = cli("linear-sync", "--attribution-upgrade")                        # no witness left to take a time from
    assert step["exit"] == 3 and "checkpoint: pending: no successful poll" in step["stdout"] and _witness()["state"] == "pending", step
    began = int(time.time())
    assert cli("linear-sync", "--checkpoint-bootstrap")["exit"] == 0 and _witness()[cp.AS_OF]["at"] >= began


def test_an_unreadable_task_id_in_a_record_is_refused_by_name(tmp_path, monkeypatch, all_assignees_spawnable):
    """With the plain comment index; an encoded one refuses such a record before."""
    conn, fake = _configured(tmp_path, monkeypatch, extra=DEFERRED + SPLIT.replace("split", "large") + CHECKPOINT + SWITCH)
    with contextlib.closing(conn):
        _seed(conn, [1], body_first="alpha")
    assert "checkpoint: confirmed" in cli("linear-sync")["stdout"]
    (issue,) = fake.issues.values()
    next(iter(issue["attachments"].values()))["metadata"]["task_id"] = [A]
    rebuilt, _, _ = _cold(tmp_path, monkeypatch)
    assert rebuilt["exit"] == 3 and "inconsistent or duplicate migrated identity" in rebuilt["stderr"], rebuilt


def test_a_held_card_leaves_no_checkpoint(fake, tmp_path, monkeypatch):
    fake.person_edit(next(i for i in fake.issues if fake.issues[i]["description"] == "alpha"), description="a person's")
    _do(kb.edit_task, A, body="the agent's")
    step = cli("linear-sync")
    assert f"conflict {A}" in step["stdout"] and "checkpoint: unavailable" in step["stdout"], step
    assert _witness()["state"] == "pending"


def test_the_names_are_bound_by_the_digest_and_checked(fake, tmp_path, monkeypatch):
    _during_send(fake, monkeypatch, lambda: _do(kb.add_comment, B, "lane-a", "late"))
    _do(kb.edit_task, A, title="alpha card, edited")
    assert "checkpoint: confirmed" in cli("linear-sync")["stdout"]
    path = cp._path(kb.kanban_db_path())
    good = json.loads(path.read_text())
    assert good[cp.AS_OF]["cards"] == {B: [0, 1, 0]}
    path.write_text(json.dumps({**good, cp.AS_OF: {**good[cp.AS_OF], "cards": {}}}))
    rebuilt, _, _ = _cold(tmp_path, monkeypatch)
    assert rebuilt["exit"] == 3 and "does not match checkpoint" in rebuilt["stderr"], rebuilt
    at, unread = good[cp.AS_OF]["at"], good[cp.AS_OF]["unread"]
    for bad in ({}, {"at": -1, "cards": {}, "unread": unread}, {"at": at, "cards": {B: [0, 0, 0]}, "unread": unread},
                {"at": at, "cards": {"x": [1, 0, 0]}, "unread": unread}, {"at": at, "cards": {}, "unread": {}},
                {"at": at, "cards": {}, "unread": {**unread, "comments": [2, 1]}},
                {"at": at, "cards": {}, "unread": {**unread, "links": ["t_0001"]}}):
        path.write_text(json.dumps({**good, cp.AS_OF: bad}))
        with pytest.raises(cp.CheckpointError):
            cp.read(path)
    path.write_text(json.dumps({**good, "state": "pending", "digest": None}))
    with pytest.raises(cp.CheckpointError):
        cp.read(path)


def test_an_older_copy_of_the_board_file_is_refused(fake, tmp_path):
    db = kb.kanban_db_path()
    with contextlib.closing(sqlite3.connect(db)) as conn, contextlib.closing(sqlite3.connect(tmp_path / "old.db")) as old:
        conn.backup(old)
    _do(kb.edit_task, A, title="alpha card, edited")
    assert cli("linear-sync")["exit"] == 0
    with contextlib.closing(sqlite3.connect(tmp_path / "old.db")) as old, contextlib.closing(sqlite3.connect(db)) as conn:
        for name, in conn.execute("SELECT name FROM sqlite_master WHERE type = 'trigger'").fetchall():
            conn.execute(f'DROP TRIGGER "{name}"')
        old.backup(conn)                                                      # in place: the same file, an earlier state
    step = cli("linear-sync")
    assert step["exit"] == 3 and "checkpoint refused" in step["stderr"], step
    assert _witness()["state"] == "pending"


def test_only_a_board_with_the_switch_has_any_of_it(tmp_path, monkeypatch, all_assignees_spawnable):
    fake = _split_board(tmp_path, monkeypatch, [1, 1, 0])
    assert cli("linear-sync")["exit"] == 0
    assert set(_witness()) == PLAIN_KEYS and not [k for k, _ in _receipts() if k == "record"]
    _do(kb.add_comment, A, "lane-a", "a write")
    assert _witness()["state"] == "pending"                                   # today's promise: the next write ends it
    _do(kb.edit_task, B, title="alpha card, edited")
    _during_send(fake, monkeypatch, lambda: _status(C, "running"))
    assert "checkpoint: unavailable: local changes" in cli("linear-sync")["stdout"]
    assert cli("linear-sync")["exit"] == 0 and set(_witness()) == PLAIN_KEYS

    cfg = kb.kanban_home() / "config.yaml"                                    # switched on later, and off again
    cfg.write_text(cfg.read_text() + SWITCH)
    _do(kb.edit_task, B, title="alpha card, edited twice")
    _during_send(fake, monkeypatch, lambda: _do(kb.add_comment, C, "lane-a", "late"))
    step = cli("linear-sync")
    assert f"not confirmed in Linear yet: 1 card(s) ({C})" in step["stdout"], step
    rebuilt, _, _ = _cold(tmp_path, monkeypatch)
    assert rebuilt["exit"] == 0 and "partial-as-of-checkpoint" in rebuilt["stdout"], rebuilt
    cfg.write_text(cfg.read_text().replace(SWITCH, ""))
    assert cli("linear-sync")["exit"] == 0 and set(_witness()) == PLAIN_KEYS
    cfg.write_text(cfg.read_text() + SWITCH.replace("true", "yes please"))
    assert "checkpoint_as_of must be a boolean" in cli("linear-sync")["stderr"]


def test_a_refused_text_keeps_its_own_name(fake, tmp_path, monkeypatch):
    """With withheld_texts on, what the send filter refuses is named there and not as a change still to be sent."""
    big = _do(kb.create_task, title="t" * 513)
    note = _do(kb.add_comment, A, "lane-a", "c" * 62_617)
    _during_send(fake, monkeypatch, lambda: _status(B, "running"))
    _do(kb.edit_task, C, title="alpha card, edited")
    step = cli("linear-sync")
    assert f"not confirmed in Linear yet: 1 card(s) ({B}) withheld_texts=2" in step["stdout"], step
    rebuilt, (stub,), _ = _cold(tmp_path, monkeypatch, big)
    assert rebuilt["exit"] == 0 and stub["recovery"]["stub"] is True, rebuilt
    assert f"withheld text: {A} comment:{note} " in rebuilt["stdout"] and f"  {B}: its title" in rebuilt["stdout"]


def test_reenrolled_board_and_attribution_upgrade_still_certify(fake, tmp_path, monkeypatch):
    _do(kb.link_tasks, A, B)
    assert cli("linear-sync")["exit"] == 0
    _do(kb.unlink_tasks, A, B)
    for verb in (("linear-sync",), ("linear-unenrol",), ("linear-sync",), ("linear-sync", "--attribution-upgrade"),
                 ("linear-sync", "--checkpoint-bootstrap")):
        step = cli(*verb)
        assert step["exit"] == 0, (verb, step)
    assert _witness()["state"] == "clean" and _witness()[cp.AS_OF]["cards"] == {}
    rebuilt, _, _ = _cold(tmp_path, monkeypatch)
    assert rebuilt["exit"] == 0 and "removed_pairs=1" in rebuilt["stdout"], rebuilt


def _during_read(monkeypatch, act, *flags):
    """A ``linear-sync`` with ``act`` once, while it reads the board for the checkpoint."""
    monkeypatch.setattr(lo, "FLUSH_BUDGET_SECONDS", 5.0)
    real = cp._certify_as_of

    def once(*args):
        monkeypatch.setattr(cp, "_certify_as_of", real)
        act()
        return real(*args)
    monkeypatch.setattr(cp, "_certify_as_of", once)
    return cli("linear-sync", *flags)


@pytest.mark.requires_wal   # without WAL a reader stops every writer, the claim's too
@pytest.mark.parametrize("pending", [True, False])
def test_a_claim_sends_while_the_board_is_read_for_the_checkpoint(fake, tmp_path, monkeypatch, pending):
    """t_40ee483b: that read takes 14 s on a big board under load. The claim does not wait for it, and ends the checkpoint
    as one right after it does, whether the witness was ``pending`` already (the sync sent something) or clean."""
    if pending:
        _do(kb.edit_task, B, title="alpha card, edited")
    claimed = []

    def claim():
        assert _witness()["state"] == ("pending" if pending else "clean")
        _do(kb.add_comment, A, "lane-a", "written before the claim")
        claimed.append(cli("claim", A))
    step = _during_read(monkeypatch, claim)
    assert claimed[0]["exit"] == step["exit"] == 0 and _witness()["state"] == "pending", (claimed, step)
    assert "checkpoint: pending: a send " in step["stdout"] and "checkpoint: confirmed" not in step["stdout"], step
    done = cli("linear-sync")
    assert done["exit"] == 0 and "checkpoint: confirmed" in done["stdout"] and _witness()["state"] == "clean", done
    rebuilt, (a,), _ = _cold(tmp_path, monkeypatch, A)
    assert rebuilt["exit"] == 0 and [c["body"] for c in a["comments"]] == ["alpha comment", "written before the claim"]


@pytest.mark.requires_wal
def test_a_claim_with_nothing_to_send_leaves_the_checkpoint_that_is_being_read(fake, tmp_path, monkeypatch):
    claimed = []
    step = _during_read(monkeypatch, lambda: claimed.append(cli("claim", A)))
    assert claimed[0]["exit"] == 0 and "checkpoint: confirmed" in step["stdout"], (claimed, step)
    assert _witness()["state"] == "clean"
    assert _cold(tmp_path, monkeypatch)[0]["exit"] == 0


@pytest.mark.requires_wal
def test_an_attribution_upgrade_confirms_no_checkpoint_that_a_claim_ended(fake, monkeypatch):
    def claim():
        _do(kb.add_comment, A, "lane-a", "written before the claim")
        assert cli("claim", A)["exit"] == 0
    step = _during_read(monkeypatch, claim, "--attribution-upgrade")
    assert "checkpoint: pending: a send " in step["stdout"] and "checkpoint: confirmed" not in step["stdout"], step
    assert _witness()["state"] == "pending"


@pytest.mark.requires_wal
@pytest.mark.parametrize("fails", [True, False])
def test_a_checkpoint_that_another_sync_wrote_during_the_read_stands(fake, monkeypatch, fails):
    newer = []

    def sync():
        assert "checkpoint: confirmed" in cli("linear-sync")["stdout"]
        newer.append(_witness())
        if fails:
            raise cp.CheckpointError("synthetic refusal")
    step = _during_read(monkeypatch, sync)
    assert ("checkpoint: unavailable: synthetic" if fails else "checkpoint: confirmed") in step["stdout"], step
    assert _witness() == newer[0] and newer[0]["state"] == "clean"


@pytest.mark.requires_wal
def test_an_unenrol_while_the_board_is_read_for_the_checkpoint_stands(fake, monkeypatch):
    left = []

    def refuse(*args):
        left.append(cli("linear-unenrol"))
        raise cp.CheckpointError("synthetic refusal")
    monkeypatch.setattr(cp, "_certify_as_of", refuse)
    step = cli("linear-sync")
    assert left[0]["exit"] == 0 and "checkpoint: unavailable: synthetic refusal" in step["stdout"], (left, step)
    assert _witness()["state"] == "retired"


@pytest.mark.requires_wal
@pytest.mark.parametrize("fails", [True, False])
@pytest.mark.parametrize("rm", [("rm",), ("rm", "--delete")])   # --delete takes the directory of the witness's lock file too
def test_a_board_removed_while_it_is_read_for_the_checkpoint_gets_none(tmp_path, monkeypatch, all_assignees_spawnable,
                                                                       rm, fails):
    """t_ca9a2ef0: the sync says what happened to the checkpoint, its own refusal first, and writes none."""
    slug = "synthetic-house"
    conn, _ = _configured(tmp_path, monkeypatch, extra=DEFERRED + SPLIT + CHECKPOINT + SWITCH)
    conn.close()
    config = kb.kanban_home() / "config.yaml"
    config.write_text(config.read_text().replace("      default:", f"      {slug}:"))
    kb.create_board(slug)
    with contextlib.closing(kb.connect(board=slug)) as conn:
        _seed(conn, [1, 0], body_first="alpha")
    assert "checkpoint: confirmed" in cli("--board", slug, "linear-sync")["stdout"]
    witness, real, done = cp._path(kb.kanban_db_path(board=slug).resolve()), cp._certify_as_of, []
    assert cp.read(witness)["state"] == "clean"

    def removed(*args):
        done.extend([cli("--board", slug, "linear-unenrol"), cli("boards", *rm, slug)])
        if fails:
            raise cp.CheckpointError("synthetic refusal")
        return real(*args)
    monkeypatch.setattr(cp, "_certify_as_of", removed)
    step = cli("--board", slug, "linear-sync")
    assert [d["exit"] for d in done] == [0, 0], done
    said = "unavailable: synthetic refusal" if fails else "pending: a send or an unenrol ended it"
    assert f"checkpoint: {said}" in step["stdout"], step
    assert not witness.exists()


def test_every_sync_confirms_while_writers_never_stop(fake, tmp_path, monkeypatch):
    """Each sync waits for the writer, not for a time: writes land before it, while it sends, and after it."""
    wrote, during = [], []

    def write(stop):
        with contextlib.closing(kb.connect()) as conn:
            while not stop.is_set():
                card = (A, B, C)[len(wrote) % 3]
                if len(wrote) % 2:
                    kb.add_comment(conn, card, "lane-b", f"note {len(wrote)}")
                else:
                    kb.edit_task(conn, card, title=f"alpha card {len(wrote)}")
                wrote.append(card)
                stop.wait(0.01)

    def more(n):
        goal = len(wrote) + n
        wait_until(lambda: len(wrote) >= goal or not writer.is_alive(), timeout=60, what=f"{n} more writes")
        assert len(wrote) >= goal, "the writer died"
        return n
    for _ in range(5):
        stop = threading.Event()
        writer = threading.Thread(target=write, args=(stop,))
        writer.start()
        try:
            more(1)
            _during_send(fake, monkeypatch, lambda: during.append(more(4)))
            step = cli("linear-sync")
            more(2)                                                           # an edit and a comment
        finally:
            stop.set()
            writer.join()
        assert "checkpoint: confirmed" in step["stdout"] and "conflict" not in step["stdout"], step
        assert _witness()["state"] == "clean"
        rebuilt, _, _ = _cold(tmp_path, monkeypatch)
        assert rebuilt["exit"] == 0 and "staged=3" in rebuilt["stdout"], rebuilt
        shutil.rmtree(tmp_path / "blank")
    assert during == [4] * 5
