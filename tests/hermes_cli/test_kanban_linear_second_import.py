"""t_608c7a7b: a person saves again while the board still has to write the record of its own import of their last save.

On a board with ``recovery_checkpoint`` an import leaves the card unsent until its record is on the issue. A save of the
person's in that gap is a second import; only an unsent change of the board's own makes it a collision. ``person_edits`` is
off. Real ``linear-sync``, ``edit`` and ``linear-release`` against the recorded GraphQL fake; made-up text, no network.
"""
from __future__ import annotations

import contextlib
import json
import sys

import pytest

from hermes_cli import (kanban_db as kb, kanban_linear_in as li, kanban_linear_out as lo, kanban_linear_person as person,
                        kanban_linear_transport as lt)
from tests.hermes_cli import test_kanban_linear_masked_texts as masked
from tests.hermes_cli.linear_fake import PERSON, RecoveryLinear
from tests.hermes_cli.test_kanban_linear_checkpoint import cold, matched
from tests.hermes_cli.test_kanban_linear_checkpoint_bootstrap import _iid
from tests.hermes_cli.test_kanban_linear_native_intake import NATIVE, _board as _native_board, _native
from tests.hermes_cli.test_kanban_linear_secret_release import _card, _state
from tests.hermes_cli.test_kanban_linear_transport import _cli_board, _rid
from tests.hermes_cli.test_kanban_linear_w5 import _inject, cli

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="fcntl board sync lock")
OLD, HALF, FULL, AGENT = "alpha note", "bravo step", "bravo step charlie record", "delta record"
board, unswitched, fake = masked.board, masked.unswitched, masked.fake   # fixtures
FIELDS = pytest.mark.parametrize("field", ["title", "body"])


class Linear(RecoveryLinear):
    """``at``: what a person does right before the next request of that name is answered, once."""

    def __init__(self) -> None:
        super().__init__()
        self.at: dict = {}

    def _answer(self, url, body, headers, timeout):
        if act := self.at.pop(json.loads(body)["operationName"], None):
            act()
        return super()._answer(url, body, headers, timeout)


class Board:
    """One card, confirmed in Linear, its title or description (``field``) still :data:`OLD`."""

    def __init__(self, tmp_path, monkeypatch, field) -> None:
        self.tmp_path, self.monkeypatch, self.field, self.fake = tmp_path, monkeypatch, field, Linear()
        _inject(monkeypatch, self.fake)
        with contextlib.closing(_cli_board(tmp_path, monkeypatch)) as conn:
            cfg = kb.kanban_home() / "config.yaml"
            cfg.write_text(cfg.read_text() + "        recovery_checkpoint: true\n        send: deferred\n")
            self.card = kb.create_task(conn, title=OLD, body=OLD, priority=75)
        self.confirmed()
        with contextlib.closing(kb.connect()) as conn:
            self.iid = _rid(conn, "card", self.card)

    def run(self, *argv):
        lt._MEMO.clear()   # a verb or a sync is a new process
        return cli(*argv)

    def sync(self):
        return self.run("linear-sync")

    def confirmed(self) -> None:
        step = self.sync()
        assert step["exit"] == 0 and "checkpoint: confirmed" in step["stdout"], step

    def save(self, text, **more) -> None:
        self.fake.person_edit(self.iid, **{"description" if self.field == "body" else "title": text}, **more)

    def edit(self, field, text) -> None:
        assert self.run("edit", self.card, f"--{field}", text)["exit"] == 0

    def rows(self, sql):
        with contextlib.closing(kb.connect()) as conn:
            return [tuple(r) for r in conn.execute(sql)]

    @property
    def held(self):
        return [r[0] for r in self.rows("SELECT reason FROM kanban_linear_out_conflict")]

    @property
    def state(self):
        with contextlib.closing(kb.connect()) as conn:
            return lo.card_state(conn, self.card)

    @property
    def both(self):
        """The field on the card, and in Linear."""
        with contextlib.closing(kb.connect()) as conn:
            task = kb.get_task(conn, self.card)
        issue = self.fake.issues[self.iid]
        return ((task.title, issue["title"]) if self.field == "title"
                else (lo.split_body(task.body)[1], issue["description"]))

    def editors(self):
        return [r[0] for r in self.rows("SELECT actor_profile FROM task_events WHERE kind = 'edited' ORDER BY id")]

    def rebuilt(self) -> None:
        """A cold rebuild matches the checkpoint."""
        with self.monkeypatch.context() as ctx:
            cold(self.tmp_path, ctx)
            matched()

    def settled(self, text) -> None:
        assert self.held == [] and self.both == (text, text) and self.state == lo.CONFIRMED
        n = len(self.fake.requests)
        self.confirmed()
        assert self.fake.ops()[n:] == ["Viewer", "Issues"] and self.both == (text, text)   # nothing is left to do
        self.rebuilt()

    def half_imported(self) -> None:
        """The first save is on the card and the record of that import is not on the issue."""
        self.save(HALF)
        self.fake.at["ReadBatch"] = down
        step = self.sync()
        assert "applied=1" in step["stdout"] and step["exit"] == 3, step
        assert self.held == [] and self.both == (HALF, HALF) and self.state == lo.PENDING


def down() -> None:
    raise TimeoutError("synthetic: down")


@pytest.fixture
def b(tmp_path, monkeypatch, all_assignees_spawnable, field):
    return Board(tmp_path, monkeypatch, field)


@FIELDS
def test_a_save_before_the_record_write_of_the_same_sync_is_a_second_import(b):
    b.save(HALF)
    b.fake.at["ReadBatch"] = lambda: b.save(FULL)
    step = b.sync()
    assert step["exit"] == 0 and "applied=1" in step["stdout"] and "checkpoint: confirmed" in step["stdout"], step
    assert b.editors() == [f"linear:{PERSON}", "linear:unknown"]
    b.settled(FULL)


@FIELDS
def test_a_save_while_the_record_is_written_is_taken_in_by_the_next_sync(b):
    b.save(HALF)
    b.fake.at["WriteBatch"] = lambda: b.save(FULL)
    step = b.sync()
    assert "applied=1" in step["stdout"] and b.held == [] and b.both == (HALF, FULL) and b.state == lo.PENDING, step
    b.confirmed()
    b.settled(FULL)


@FIELDS
def test_a_save_between_two_syncs_with_the_record_still_unwritten_is_a_second_import(b):
    b.half_imported()
    b.save(FULL)
    b.confirmed()
    b.settled(FULL)


@FIELDS
@pytest.mark.parametrize("same_sync", [True, False])
def test_a_save_that_is_taken_back_before_the_record_write_is_followed(b, same_sync):
    if same_sync:
        b.save(HALF)
        b.fake.at["ReadBatch"] = lambda: b.save(OLD)
    else:
        b.half_imported()
        b.save(OLD)
    b.confirmed()
    b.settled(OLD)


@FIELDS
def test_a_priority_the_person_set_in_the_same_save_comes_in_too(b):
    b.half_imported()
    b.save(FULL, priority=1)
    b.confirmed()
    assert b.held == [] and b.both == (FULL, FULL)
    b.confirmed()
    assert b.rows("SELECT priority FROM tasks") == [(90,)] and b.fake.issues[b.iid]["priority"] == 1
    b.settled(FULL)


@FIELDS
def test_a_status_the_board_has_not_sent_yet_goes_out_beside_the_persons_text(b):
    b.half_imported()
    assert b.run("archive", b.card)["exit"] == 0
    b.save(FULL)
    b.confirmed()
    assert b.fake.issues[b.iid]["state"] == "state-archived"
    b.settled(FULL)


def test_a_second_save_beside_a_mask_keeps_the_hidden_line(fake, monkeypatch):
    card = _card("job", masked.BODY)
    assert cli("linear-sync")["exit"] == 0
    iid = _iid(fake, card)
    sent = fake.issues[iid]["description"]
    fake.person_edit(iid, description=sent.replace("Fix", "Check"))
    with monkeypatch.context() as ctx:
        ctx.setattr(fake, "_ReadBatch", lambda v: down())
        assert cli("linear-sync")["exit"] == 3
    fake.person_edit(iid, description=sent.replace("Fix", "Check and log"))
    step = cli("linear-sync")
    assert step["exit"] == 0 and "checkpoint: confirmed" in step["stdout"], step
    assert masked._body(card) == masked.BODY.replace("Fix", "Check and log") and _state(card) == lo.CONFIRMED


@FIELDS
def test_a_second_save_of_an_issue_a_person_created(tmp_path, monkeypatch, all_assignees_spawnable, field):
    """Such a card is unsent after every import, with a checkpoint or without."""
    linear = Linear()
    _inject(monkeypatch, linear)
    _native_board(tmp_path, monkeypatch, creators=[PERSON])
    _native(linear, title=OLD, description=OLD)
    assert cli("linear-sync")["exit"] == 0
    key = "description" if field == "body" else "title"
    linear.person_edit(NATIVE, **{key: HALF})
    linear.at["ReadBatch"] = lambda: linear.person_edit(NATIVE, **{key: FULL})
    step = cli("linear-sync")
    assert step["exit"] == 0 and "applied=1" in step["stdout"], step
    with contextlib.closing(kb.connect()) as conn:
        (card, text), = conn.execute(f"SELECT id, {field} FROM tasks").fetchall()
        assert text.endswith(FULL) and lo.card_state(conn, card) == lo.CONFIRMED


@FIELDS
def test_a_second_save_the_poll_would_refuse_of_an_issue_a_person_created_is_held(
        tmp_path, monkeypatch, all_assignees_spawnable, field):
    linear = Linear()
    _inject(monkeypatch, linear)
    _native_board(tmp_path, monkeypatch, creators=[PERSON])
    _native(linear, title=OLD, description=OLD)
    assert cli("linear-sync")["exit"] == 0
    key = "description" if field == "body" else "title"
    linear.person_edit(NATIVE, **{key: HALF})
    linear.at["ReadBatch"] = lambda: linear.person_edit(NATIVE, **{key: "x" * 50001})
    step = cli("linear-sync")
    assert step["exit"] == 3 and "applied=1" in step["stdout"], step
    with contextlib.closing(kb.connect()) as conn:
        assert [r[0] for r in conn.execute("SELECT reason FROM kanban_linear_out_conflict")] == [f"person_edit {field}"]
        (text,), = conn.execute(f"SELECT {field} FROM tasks").fetchall()
        assert text.endswith(HALF)


# --- what the board has not sent is never overwritten -----------------------------------------------------------------

@FIELDS
@pytest.mark.parametrize("first", ["board", "person"])
def test_the_same_field_changed_on_the_board_too_is_still_held(b, first):
    b.half_imported()
    acts = [lambda: b.edit(b.field, AGENT), lambda: b.save(FULL)]
    for act in acts if first == "board" else reversed(acts):
        act()
    assert b.sync()["exit"] == 3
    assert b.held == [f"person_edit {b.field}"] and b.both == (AGENT, FULL)


@FIELDS
def test_another_field_changed_on_the_board_is_still_held(b):
    """Merging by field is what ``person_edits`` adds."""
    b.half_imported()
    b.edit("title" if b.field == "body" else "body", AGENT)
    b.save(FULL)
    assert b.sync()["exit"] == 3
    assert b.held == [f"person_edit {b.field}"] and b.both == (HALF, FULL)


@FIELDS
def test_a_text_the_board_took_back_after_a_send_that_may_have_landed_is_still_held(b):
    b.edit(b.field, AGENT)
    b.fake.lose.add("WriteBatch")
    b.fake.at["WriteBatch"] = lambda: b.fake.at.update(ReadBatch=down)
    assert b.sync()["exit"] == 3 and b.both == (AGENT, AGENT) and b.state == lo.PENDING
    b.edit(b.field, OLD)
    b.save(FULL)
    assert b.sync()["exit"] == 3
    assert b.held == [f"person_edit {b.field}"] and b.both == (OLD, FULL)


@FIELDS
@pytest.mark.parametrize("mine", [True, False], ids=["the board's text", "an import"])
def test_a_read_that_lags_behind_is_not_taken_for_a_save(b, mine):
    """Linear shows the text from before the one that both sides had last. It is held, as before."""
    behind = b.fake._node(b.fake.issues[b.iid])
    if mine:
        b.edit(b.field, AGENT)
        b.confirmed()
        assert b.run("archive", b.card)["exit"] == 0
    else:
        b.half_imported()
    b.fake._old[b.iid], b.fake.stale[b.iid] = behind, 1
    assert b.sync()["exit"] == 3
    assert b.held == [f"person_edit {b.field}"] and b.both == ((AGENT,) * 2 if mine else (HALF,) * 2)


@FIELDS
def test_a_read_from_before_an_agent_release_was_confirmed_does_not_undo_it(b):
    """It is newer than the last import, and older than the board's text that Linear has confirmed since."""
    b.half_imported()
    b.edit(b.field, AGENT)
    b.save(FULL)
    assert b.sync()["exit"] == 3 and b.held == [f"person_edit {b.field}"]
    behind = b.fake._node(b.fake.issues[b.iid])
    assert b.run("linear-release", b.card, "--stands", "agent")["exit"] == 0
    b.confirmed()
    assert b.both == (AGENT, AGENT) and b.run("archive", b.card)["exit"] == 0
    b.fake._old[b.iid], b.fake.stale[b.iid] = behind, 1
    assert b.sync()["exit"] == 3
    assert b.held == [f"person_edit {b.field}"] and b.both == (AGENT, AGENT)


@FIELDS
def test_an_old_read_is_not_dated_by_a_newer_one(b):
    """A single card's flush asks Linear anew for every read. The text and its date are of the same one."""
    b.half_imported()
    b.edit(b.field, AGENT)
    b.save(FULL)
    assert b.sync()["exit"] == 3
    behind = b.fake._node(b.fake.issues[b.iid])
    assert b.run("linear-release", b.card, "--stands", "agent")["exit"] == 0
    b.confirmed()
    with contextlib.closing(kb.connect()) as conn:
        assert kb.archive_task(conn, b.card)
        b.fake.person_edit(b.iid, priority=1)   # no text: the issue is newer than its last confirmation
        b.fake._old[b.iid], b.fake.stale[b.iid] = behind, 1
        assert lo.flush(conn, b.card, lo.linear_gate(conn).transport.bind(conn)).status == lo.CONFLICT
    assert b.both == (AGENT, AGENT) and b.held == [f"person_edit {b.field}"]


@FIELDS
def test_an_old_read_that_confirms_does_not_make_a_later_old_read_a_save(b):
    """Linear had the board's text, then the person's, then the board's again. Two reads lag, in that order."""
    b.edit(b.field, AGENT)
    b.confirmed()
    first = b.fake._node(b.fake.issues[b.iid])
    b.edit(b.field, HALF)
    b.save(FULL)
    assert b.sync()["exit"] == 3
    behind = b.fake._node(b.fake.issues[b.iid])
    b.edit(b.field, AGENT)
    assert b.run("linear-release", b.card, "--stands", "agent")["exit"] == 0
    b.confirmed()
    for old, status in ((first, 0), (behind, 3)):
        with contextlib.closing(kb.connect()) as conn, kb.write_txn(conn):
            lo.mark_card(conn, b.card)
        b.fake._old[b.iid], b.fake.stale[b.iid] = old, 1
        assert b.sync()["exit"] == status and b.fake.stale[b.iid] == 0
    assert b.both == (AGENT, AGENT) and b.held == [f"person_edit {b.field}"]


def undated(b) -> None:
    """``b``'s card as one last confirmed before a confirmation kept the date of its read."""
    with contextlib.closing(kb.connect()) as conn, kb.write_txn(conn):
        assert conn.execute("DELETE FROM linear_in_watermarks WHERE field = ?", (li.CONFIRMED,)).rowcount == 1


@FIELDS
def test_an_old_read_of_a_card_with_no_dated_confirmation_is_held(b):
    """The board's text is newer than the person's, and nothing on the board says so."""
    b.half_imported()
    b.edit(b.field, AGENT)
    b.save(FULL)
    assert b.sync()["exit"] == 3
    behind = b.fake._node(b.fake.issues[b.iid])
    assert b.run("linear-release", b.card, "--stands", "agent")["exit"] == 0
    b.confirmed()
    undated(b)
    assert b.run("archive", b.card)["exit"] == 0
    b.fake._old[b.iid], b.fake.stale[b.iid] = behind, 1
    assert b.sync()["exit"] == 3
    assert b.held == [f"person_edit {b.field}"] and b.both == (AGENT, AGENT)


@FIELDS
def test_a_second_save_is_taken_in_again_from_the_next_confirmation_on(b):
    undated(b)
    b.half_imported()
    b.save(FULL)
    assert b.sync()["exit"] == 3
    assert b.held == [f"person_edit {b.field}"] and b.both == (HALF, FULL)
    assert b.run("linear-release", b.card, "--stands", "person")["exit"] == 0
    b.confirmed()
    b.half_imported()
    b.save(FULL)
    b.confirmed()
    b.settled(FULL)


@FIELDS
def test_a_reread_from_before_the_save_just_taken_in_is_not_held_against_it(b):
    """A single card's flush reads again after the import, and that read may lag."""
    b.half_imported()
    behind = b.fake._node(b.fake.issues[b.iid])
    b.save(FULL)

    def lag():
        b.fake._old[b.iid], b.fake.stale[b.iid] = behind, 1
    b.fake.at["Issue"] = lambda: b.fake.at.update(Issue=lag)
    with contextlib.closing(kb.connect()) as conn:
        got = lo.flush(conn, b.card, lo.linear_gate(conn).transport.bind(conn))
    assert b.fake.stale[b.iid] == 0 and (got.status, got.reason) == (lo.PENDING, person.MOVED)
    assert b.held == [] and b.both == (FULL, FULL)
    b.confirmed()
    b.settled(FULL)


def test_a_flush_before_the_first_poll_of_a_board_takes_a_save_in(tmp_path, monkeypatch, all_assignees_spawnable):
    b = Board(tmp_path, monkeypatch, "title")
    with contextlib.closing(kb.connect()) as conn:
        conn.execute("DROP TABLE linear_in_watermarks")
        transport = lo.linear_gate(conn).transport.bind(conn)
        kb.edit_task(conn, b.card, title=HALF)
        assert lo.flush(conn, b.card, transport).status == lo.CONFIRMED
        b.save(FULL)
        assert kb.archive_task(conn, b.card)
        assert lo.flush(conn, b.card, transport).status == lo.CONFIRMED
    assert b.both == (FULL, FULL)


@FIELDS
def test_a_board_write_while_the_save_is_taken_in_is_not_overwritten(b):
    b.half_imported()
    b.save(FULL)
    real = kb.edit_task

    def raced(conn, card, **values):
        b.monkeypatch.setattr(kb, "edit_task", real)
        with contextlib.closing(kb.connect()) as other:
            head = lo.split_body(kb.get_task(other, card).body)[0] if b.field == "body" else ""
            real(other, card, **{b.field: head + AGENT})
        return real(conn, card, **values)
    b.monkeypatch.setattr(kb, "edit_task", raced)
    assert b.sync()["exit"] == 3
    assert b.held == [] and b.both == (AGENT, FULL) and b.state == lo.PENDING
    assert b.sync()["exit"] == 3
    assert b.held == [f"person_edit {b.field}"] and b.both == (AGENT, FULL)


@pytest.mark.parametrize("field", ["body"])
def test_a_description_led_by_an_origin_line_is_still_held(b):
    b.half_imported()
    b.save("origin: alpha")
    assert b.sync()["exit"] == 3
    assert b.held == [lo.ORIGIN_LINE] and b.both == (HALF, "origin: alpha")


@FIELDS
def test_a_save_a_rule_of_the_board_refuses_is_held(b):
    b.half_imported()
    b.save(FULL)

    def refuse(*a, **kw):
        raise ValueError("synthetic rule")
    b.monkeypatch.setattr(kb, "edit_task", refuse)
    assert b.sync()["exit"] == 3
    assert b.held == [f"person_edit {b.field}"] and b.both == (HALF, FULL)


# --- a card that main already holds -----------------------------------------------------------------------------------

@FIELDS
@pytest.mark.parametrize("stands,text", [("person", FULL), ("agent", HALF)])
def test_a_release_clears_a_hold_recorded_before_this_fix(b, stands, text):
    b.save(HALF)
    b.fake.at["ReadBatch"] = lambda: b.save(FULL)
    with b.monkeypatch.context() as ctx:
        ctx.setattr(li, "saved_again", lambda *a: "")
        assert b.sync()["exit"] == 3
    assert b.held == [f"person_edit {b.field}"] and b.both == (HALF, FULL)
    assert b.sync()["exit"] == 3 and b.held == [f"person_edit {b.field}"]   # it does not end by itself
    step = b.run("linear-release", b.card, "--stands", stands)
    assert step["exit"] == 0 and b.held == [], step
    b.confirmed()
    b.settled(text)
