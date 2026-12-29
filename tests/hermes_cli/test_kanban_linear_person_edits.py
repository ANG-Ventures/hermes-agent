"""t_5ec46d74: ``person_edits: true``, what a person does in Linear to a card an agent also writes. Real ``linear-sync``,
``edit``, ``claim`` and ``linear-release`` against the recorded GraphQL fake; made-up text, no network."""
from __future__ import annotations

import contextlib
import json
import sys

import pytest

from hermes_cli import kanban_backend_setting as settings, kanban_db as kb
from hermes_cli import kanban_linear_checkpoint as cp, kanban_linear_out as lo
from hermes_cli import kanban_linear_mask as km, kanban_linear_person as person, kanban_linear_transport as lt
from tests.hermes_cli.linear_fake import ME, OTHER_TEAM, PERSON, TOO_MANY, Clock
from tests.hermes_cli.test_kanban_linear_b2 import _id, _linear_home
from tests.hermes_cli.test_kanban_linear_comment_attribution import ATTR
from tests.hermes_cli.test_kanban_linear_large_enrollment import LARGE_SOURCE
from tests.hermes_cli.test_kanban_linear_masked_texts import BODY as SECRET_BODY, LINE, VALUE
from tests.hermes_cli.test_kanban_linear_native_intake import NATIVE, _board as _native_board, _candidate, _native
from tests.hermes_cli.test_kanban_linear_panel import PANEL
from tests.hermes_cli.test_kanban_linear_split_index import _board as _split_board, _cold
from tests.hermes_cli.test_kanban_linear_transport import FakeLinear, _rid
from tests.hermes_cli.test_kanban_linear_w5 import _inject, cli

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="fcntl board sync lock")
EDITS, KEY = "        person_edits: true\n", "        person_edits: true\n        person_comments: true\n"
OLD, AGENT, HUMAN = "alpha card", "alpha card two", "bravo card"
HOLD = "On hold: "


def lift(monkeypatch):
    """``person_edits`` is refused beside an enrollment profile and beside masked texts (t_9ff7880c). The code for both is still
    there, and so are its tests: this is what turning them on together again would do."""
    monkeypatch.setattr(settings, "person_edits", lambda entry: settings._switch(entry, settings.PERSON_EDITS_KEY))


class Board:
    """One card, confirmed in Linear at priority 75 (bucket 2). ``split``: the profile the default board has."""

    def __init__(self, tmp_path, monkeypatch, *, split=False, on=True, send="deferred", comments=1, extra=""):
        self.tmp_path, self.monkeypatch, self.split = tmp_path, monkeypatch, split
        if split:
            lift(monkeypatch)
            self.fake = _split_board(tmp_path, monkeypatch, [comments], extra=(KEY if on else "") + extra,
                                     authors=("lane-a",))
            self.card = "t_00000000"
        else:
            self.fake = FakeLinear()
            _linear_home(tmp_path, monkeypatch, self.fake, send=send)
            if on:
                self.switch(True)
            self.card = _id(cli("create", OLD, "--body", "alpha note", "--assignee", "lane-a", "--priority", "75", "--json"))
        assert self.sync()["exit"] == 0
        if split:
            self.edit("--title", OLD, "--body", "alpha note", "--priority", "75")
            assert self.sync()["exit"] == 0
        with contextlib.closing(kb.connect()) as conn:
            self.iid = _rid(conn, "card", self.card)
        self.start = len(self.fake.requests)

    def switch(self, on):
        cfg = kb.kanban_home() / "config.yaml"
        cfg.write_text(cfg.read_text().replace(KEY, "") + (KEY if on else ""))

    def run(self, *argv):
        lt._MEMO.clear()   # a verb or a sync is a new process
        return cli(*argv)

    def sync(self):
        return self.run("linear-sync")

    def edit(self, *argv):
        assert self.run("edit", self.card, *argv)["exit"] == 0

    @property
    def issue(self):
        i = self.fake.issues[self.iid]
        return i["title"], i["description"], i["priority"]

    @property
    def local(self):
        with contextlib.closing(kb.connect()) as conn:
            t = kb.get_task(conn, self.card)
        return t.title, lo.split_body(t.body)[1], t.priority

    def rows(self, sql, *args):
        with contextlib.closing(kb.connect()) as conn:
            return [tuple(r) for r in conn.execute(sql, args)]

    @property
    def held(self):
        return [r[0] for r in self.rows("SELECT reason FROM kanban_linear_out_conflict")]

    @property
    def state(self):
        with contextlib.closing(kb.connect()) as conn:
            return lo.card_state(conn, self.card)

    def events(self, kind):
        return [(json.loads(p), a) for p, a in self.rows(
            "SELECT payload, actor_profile FROM task_events WHERE kind = ? ORDER BY id", kind)]

    def notes(self):
        return self.rows("SELECT author, body FROM task_comments WHERE author LIKE 'linear:%' ORDER BY id")

    def said(self):
        return [c["body"] for c in self.fake.comments.values() if c["user"] == ME and c["body"].startswith(HOLD)]

    def sent(self, op):
        return [v for o, v in self.fake.requests[self.start:] if o == op]


@pytest.fixture(params=[False, True], ids=["plain", "split"])
def b(request, tmp_path, monkeypatch, all_assignees_spawnable):
    return Board(tmp_path, monkeypatch, split=request.param)


# --- 1. merge by field ------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("mine,theirs,both", [
    (("--body", "alpha step"), {"title": HUMAN}, (HUMAN, "alpha step")),
    (("--title", AGENT), {"description": "bravo step"}, (AGENT, "bravo step")),
])
def test_a_person_and_an_agent_change_different_fields_and_both_stand(b, mine, theirs, both):
    b.edit(*mine)
    b.fake.person_edit(b.iid, **theirs)
    step = b.sync()
    assert step["exit"] == 0 and b.held == [] and b.said() == [], step
    assert b.local[:2] == b.issue[:2] == both and b.state == lo.CONFIRMED
    assert b.events("edited")[-1][1] == f"linear:{PERSON}"         # the import is the person's, by name
    if "description" in theirs and not b.split:                    # the board's own first line stays on the card
        assert b.rows("SELECT body FROM tasks")[0][0].startswith("origin: ")
    n = len(b.fake.comments)
    assert b.sync()["exit"] == 0 and b.local[:2] == b.issue[:2] == both and len(b.fake.comments) == n


def test_the_same_change_on_both_sides_is_no_collision(b):
    b.edit("--title", HUMAN, "--body", "alpha step")
    b.fake.person_edit(b.iid, title=HUMAN)
    assert b.sync()["exit"] == 0 and b.held == []
    assert b.local[:2] == b.issue[:2] == (HUMAN, "alpha step")


def test_a_field_both_changed_is_held_with_both_texts_and_the_others_still_merge(b):
    b.edit("--title", AGENT)
    b.fake.person_edit(b.iid, title=HUMAN, description="bravo step")
    assert b.sync()["exit"] == 3
    assert b.held == ["person_edit title"] and b.state == lo.CONFLICT
    assert b.local[:2] == (AGENT, "bravo step") and b.issue[:2] == (HUMAN, "bravo step")


@pytest.mark.parametrize("stands,title", [("agent", AGENT), ("person", HUMAN)])
def test_a_release_decides_the_held_field_only(b, stands, title):
    b.edit("--title", AGENT)
    b.fake.person_edit(b.iid, title=HUMAN)
    assert b.sync()["exit"] == 3
    b.edit("--priority", "10")                                     # the agent goes on while the card is held
    b.fake.person_edit(b.iid, description="bravo step")            # and so does the person
    step = b.run("linear-release", b.card, "--stands", stands)
    assert step["exit"] == 0, step
    assert b.sync()["exit"] == 0 and b.held == []
    assert b.local == (title, "bravo step", 10) and b.issue == (title, "bravo step", 4) and b.state == lo.CONFIRMED


def test_a_person_release_keeps_what_only_the_agent_changed(b):
    b.edit("--title", AGENT, "--body", "alpha step")
    b.fake.person_edit(b.iid, title=HUMAN)
    assert b.sync()["exit"] == 3
    assert b.run("linear-release", b.card, "--stands", "person")["exit"] == 0
    assert b.local[:2] == b.issue[:2] == (HUMAN, "alpha step") and b.state == lo.CONFIRMED


def test_an_agents_edit_during_a_person_release_stands(b):
    b.edit("--title", AGENT)
    b.fake.person_edit(b.iid, title=HUMAN)
    assert b.sync()["exit"] == 3
    real = lo._txn

    def raced(conn):
        b.monkeypatch.setattr(lo, "_txn", real)
        with contextlib.closing(kb.connect()) as other:
            head = lo.split_body(kb.get_task(other, b.card).body)[0]
            kb.edit_task(other, b.card, body=head + "alpha step")
        return real(conn)
    texts = lo._guarded

    def armed(payload):                                            # the first thing after Linear's two reads
        b.monkeypatch.setattr(lo, "_guarded", texts)
        b.monkeypatch.setattr(lo, "_txn", raced)
        return texts(payload)
    release = lo.clear_conflict

    def clear(*a, **kw):
        b.monkeypatch.setattr(lo, "_guarded", armed)
        return release(*a, **kw)
    b.monkeypatch.setattr(lo, "clear_conflict", clear)
    step = b.run("linear-release", b.card, "--stands", "person")
    assert step["exit"] == 0 and b.sync()["exit"] == 0, step
    assert b.local[:2] == b.issue[:2] == (HUMAN, "alpha step") and b.state == lo.CONFIRMED


def test_an_edit_between_our_write_and_its_read_back_is_merged_by_the_next_sync(b):
    b.edit("--body", "alpha step")
    real = b.fake._write_batch

    def then_person(query, v):
        b.monkeypatch.setattr(b.fake, "_write_batch", real)
        reply = real(query, v)
        b.fake.person_edit(b.iid, title=HUMAN)
        return reply
    b.monkeypatch.setattr(b.fake, "_write_batch", then_person)
    step = b.sync()
    assert step["exit"] == 3 and person.DURING_SEND in step["stdout"] and b.held == [], step
    assert b.sync()["exit"] == 0 and b.held == []
    assert b.local[:2] == b.issue[:2] == (HUMAN, "alpha step")


def test_a_write_that_landed_unread_is_not_taken_for_the_persons(b):
    """The agent's text reached Linear and the read-back was lost. The agent writes that field again and the person
    another one: what Linear holds of the agent's is the agent's own, so nothing collides."""
    write, read = b.fake._write_batch, b.fake._ReadBatch

    def lost(v):
        raise OSError("synthetic outage")

    def then_down(query, v):
        reply = write(query, v)
        b.monkeypatch.setattr(b.fake, "_ReadBatch", lost)
        return reply
    b.monkeypatch.setattr(b.fake, "_write_batch", then_down)
    b.edit("--body", "alpha step")
    assert b.sync()["exit"] == 3 and b.issue[1] == "alpha step" and b.state == lo.PENDING
    b.monkeypatch.setattr(b.fake, "_write_batch", write)
    b.monkeypatch.setattr(b.fake, "_ReadBatch", read)
    b.edit("--body", "alpha step two")
    b.fake.person_edit(b.iid, title=HUMAN)
    step = b.sync()
    assert step["exit"] == 0 and b.held == [] and b.said() == [], step
    assert b.local[:2] == b.issue[:2] == (HUMAN, "alpha step two") and b.state == lo.CONFIRMED


@pytest.mark.parametrize("read_back", [True, False])
def test_a_write_that_did_not_land_is_no_base_for_the_other_field(b, read_back):
    """The agent's title and body never reached Linear, then a person wrote that same title and another body: the equal
    title is no proof that the send landed, so the body is a collision."""
    write, read = b.fake._write_batch, b.fake._ReadBatch

    def lost(v):
        raise OSError("synthetic outage")

    def down(query, v):
        if not read_back:
            b.monkeypatch.setattr(b.fake, "_ReadBatch", lost)
        raise OSError("synthetic outage")
    b.monkeypatch.setattr(b.fake, "_write_batch", down)
    b.edit("--title", HUMAN, "--body", "alpha step")
    assert b.sync()["exit"] == 3 and b.issue[:2] == (OLD, "alpha note")
    b.monkeypatch.setattr(b.fake, "_write_batch", write)
    b.monkeypatch.setattr(b.fake, "_ReadBatch", read)
    b.fake.person_edit(b.iid, title=HUMAN, description="bravo step")
    assert b.sync()["exit"] == 3 and b.held == ["person_edit body"] and len(b.said()) == 1
    assert (b.local[1], b.issue[1]) == ("alpha step", "bravo step")


def test_a_person_who_writes_half_of_what_the_agent_could_not_send_collides_with_nothing(b):
    write = b.fake._write_batch

    def down(query, v):
        raise OSError("synthetic outage")
    b.monkeypatch.setattr(b.fake, "_write_batch", down)
    b.edit("--title", HUMAN, "--body", "alpha step")
    assert b.sync()["exit"] == 3
    b.monkeypatch.setattr(b.fake, "_write_batch", write)
    b.fake.person_edit(b.iid, title=HUMAN)
    assert b.sync()["exit"] == 0 and b.held == [] and b.said() == []
    assert b.local[:2] == b.issue[:2] == (HUMAN, "alpha step") and b.state == lo.CONFIRMED


def test_a_write_whose_reply_was_lost_is_still_our_own_text(b):
    """Reply and read-back are lost, the text landed. What Linear holds of it is the agent's, not a person's."""
    read = b.fake._ReadBatch

    def lost(v):
        raise OSError("synthetic outage")
    write = b.fake._write_batch

    def then_down(query, v):
        write(query, v)
        b.monkeypatch.setattr(b.fake, "_ReadBatch", lost)
        raise TimeoutError("synthetic lost reply")
    b.monkeypatch.setattr(b.fake, "_write_batch", then_down)
    b.edit("--body", "alpha step")
    assert b.sync()["exit"] == 3 and b.issue[1] == "alpha step"
    b.monkeypatch.setattr(b.fake, "_write_batch", write)
    b.monkeypatch.setattr(b.fake, "_ReadBatch", read)
    b.edit("--body", "alpha step two")
    b.fake.person_edit(b.iid, title=HUMAN)
    assert b.sync()["exit"] == 0 and b.held == []
    assert b.local[:2] == b.issue[:2] == (HUMAN, "alpha step two") and b.state == lo.CONFIRMED


@pytest.mark.parametrize("mine,held,local", [
    (("--body", "alpha step"), [], (HUMAN, "alpha step")), (("--title", AGENT), ["person_edit title"], (AGENT, "alpha note"))])
def test_a_person_who_edits_a_new_card_we_never_confirmed_is_not_overwritten(b, mine, held, local):
    """The card's first send landed, its reply and its read-back did not."""
    write, read = b.fake._write_batch, b.fake._ReadBatch

    def lost(v):
        raise OSError("synthetic outage")

    def then_down(query, v):
        write(query, v)
        b.monkeypatch.setattr(b.fake, "_ReadBatch", lost)
        raise TimeoutError("synthetic lost reply")
    b.monkeypatch.setattr(b.fake, "_write_batch", then_down)
    b.card = _id(b.run("create", OLD, "--body", "alpha note", "--assignee", "lane-a", "--priority", "75", "--json"))
    assert b.sync()["exit"] == 3
    b.monkeypatch.setattr(b.fake, "_write_batch", write)
    b.monkeypatch.setattr(b.fake, "_ReadBatch", read)
    with contextlib.closing(kb.connect()) as conn:
        b.iid = _rid(conn, "card", b.card)
    b.fake.person_edit(b.iid, title=HUMAN)
    b.edit(*mine)
    assert b.sync()["exit"] == (3 if held else 0) and b.held == held
    assert b.local[:2] == local and b.issue[0] == HUMAN


def _bullets(b):
    """Linear stores ``* one`` as ``- one`` and a bare link as a Markdown one."""
    def stored(text):
        return text.replace("* ", "- ").replace("see https://x.test", "see [https://x.test](<https://x.test>)")
    for name in ("_IssueCreate", "_IssueUpdate"):
        def rewrite(v, real=getattr(b.fake, name)):
            text = v["input"].get("description")
            return real(v if text is None else {**v, "input": {**v["input"], "description": stored(text)}})
        b.monkeypatch.setattr(b.fake, name, rewrite)


def _new_card_unread(b, body):
    """A card whose first send landed, its reply and its read-back did not."""
    write, read = b.fake._write_batch, b.fake._ReadBatch

    def lost(v):
        raise OSError("synthetic outage")

    def then_down(query, v):
        write(query, v)
        b.monkeypatch.setattr(b.fake, "_ReadBatch", lost)
        raise TimeoutError("synthetic lost reply")
    b.monkeypatch.setattr(b.fake, "_write_batch", then_down)
    b.card = _id(b.run("create", OLD, "--body", body, "--assignee", "lane-a", "--priority", "75", "--json"))
    assert b.sync()["exit"] == 3
    b.monkeypatch.setattr(b.fake, "_write_batch", write)
    b.monkeypatch.setattr(b.fake, "_ReadBatch", read)
    with contextlib.closing(kb.connect()) as conn:
        b.iid = _rid(conn, "card", b.card)


@pytest.mark.parametrize("mine,theirs,local", [
    ((), {}, (OLD, "* one")),
    ((), {"title": HUMAN}, (HUMAN, "* one")),
    (("--body", "* two"), {}, (OLD, "* two")),                     # our record on the issue says what was sent
    (("--body", "* two"), {"title": HUMAN}, (HUMAN, "* two")),
])
def test_linears_own_form_of_a_first_send_is_not_a_persons_edit(
        tmp_path, monkeypatch, all_assignees_spawnable, mine, theirs, local):
    b = Board(tmp_path, monkeypatch, split=True)                   # a board of synthetic words sends no Markdown
    _bullets(b)
    _new_card_unread(b, "* one")
    assert b.issue[1] == "- one"
    if theirs:
        b.fake.person_edit(b.iid, **theirs)
    if mine:
        b.edit(*mine)
    step = b.sync()
    assert step["exit"] == 0 and b.held == [] and b.said() == [], step
    assert b.local[:2] == local and b.issue[:2] == (local[0], local[1].replace("* ", "- ")) and b.state == lo.CONFIRMED


def test_a_form_we_cannot_tell_from_a_persons_edit_is_held_with_both_texts(tmp_path, monkeypatch, all_assignees_spawnable):
    b = Board(tmp_path, monkeypatch, split=True)
    _bullets(b)
    _new_card_unread(b, "see https://x.test")
    assert b.sync()["exit"] == 3 and b.held == ["person_edit body"] and len(b.said()) == 1
    assert b.local[1] == "see https://x.test" and b.issue[1].startswith("see [https")
    assert b.run("linear-release", b.card, "--stands", "agent")["exit"] == 0 and b.sync()["exit"] == 0
    assert b.local[1] == "see https://x.test" and b.state == lo.CONFIRMED


def _lose_the_reply(b):
    """The next write lands; its reply and its read-back are lost. Returns what brings both back."""
    write, read = b.fake._write_batch, b.fake._ReadBatch

    def lost(v):
        raise OSError("synthetic outage")

    def then_down(query, v):
        write(query, v)
        b.monkeypatch.setattr(b.fake, "_ReadBatch", lost)
        raise TimeoutError("synthetic lost reply")
    b.monkeypatch.setattr(b.fake, "_write_batch", then_down)

    def back():
        b.monkeypatch.setattr(b.fake, "_write_batch", write)
        b.monkeypatch.setattr(b.fake, "_ReadBatch", read)
    return back


def test_an_agent_who_goes_back_after_an_unproven_send_is_not_overwritten_by_it(
        tmp_path, monkeypatch, all_assignees_spawnable):
    """``* two`` landed as ``- two`` with no reply, and the agent took its text back: ``- two`` is nobody's edit for sure."""
    b = Board(tmp_path, monkeypatch, split=True)
    _bullets(b)
    back = _lose_the_reply(b)
    b.edit("--body", "* two")
    assert b.sync()["exit"] == 3 and b.issue[1] == "- two"
    back()
    b.edit("--body", "alpha note")
    assert b.sync()["exit"] == 3 and b.held == ["person_edit body"] and len(b.said()) == 1
    assert (b.local[1], b.issue[1]) == ("alpha note", "- two")
    assert b.run("linear-release", b.card, "--stands", "agent")["exit"] == 0 and b.sync()["exit"] == 0
    assert b.local[1] == b.issue[1] == "alpha note" and b.state == lo.CONFIRMED


def test_an_agents_revert_and_a_persons_edit_of_one_field_collide(tmp_path, monkeypatch, all_assignees_spawnable):
    """The issue took the agent's body and its record failed. The agent goes back to the older body, the person writes a
    third one."""
    b = Board(tmp_path, monkeypatch, split=True)
    fake, attach = b.fake, b.fake._AttachmentCreate
    monkeypatch.setattr(fake, "_stored", lambda iid: {k: fake._node(fake.issues[iid])[k] for k in (
        "id", "title", "description", "priority", "state", "team")})
    monkeypatch.setattr(fake, "_AttachmentCreate", lambda v: ({"attachmentCreate": None}, "synthetic failure"))
    b.edit("--body", LARGE_SOURCE)
    assert b.sync()["exit"] == 3 and b.issue[1] == LARGE_SOURCE
    monkeypatch.setattr(fake, "_AttachmentCreate", attach)
    b.edit("--body", "alpha note")
    fake.person_edit(b.iid, description="bravo step")
    assert b.sync()["exit"] == 3 and b.held == ["person_edit body"]
    assert (b.local[1], b.issue[1]) == ("alpha note", "bravo step")


def test_a_first_send_linear_answered_needs_no_guess(tmp_path, monkeypatch, all_assignees_spawnable):
    """The issue took the new card and answered with its own form of the body, the record failed: that form is ours."""
    b = Board(tmp_path, monkeypatch, split=True)
    _bullets(b)
    fake, attach = b.fake, b.fake._AttachmentCreate
    monkeypatch.setattr(fake, "_stored", lambda iid: {k: fake._node(fake.issues[iid])[k] for k in (
        "id", "title", "description", "priority", "state", "team")})
    monkeypatch.setattr(fake, "_AttachmentCreate", lambda v: ({"attachmentCreate": None}, "synthetic failure"))
    b.card = _id(b.run("create", OLD, "--body", "* " + LARGE_SOURCE, "--assignee", "lane-a", "--priority", "75", "--json"))
    assert b.sync()["exit"] == 3 and b.rows("SELECT COUNT(*) FROM kanban_linear_out_issue_ack") == [(1,)]
    monkeypatch.setattr(fake, "_AttachmentCreate", attach)
    with contextlib.closing(kb.connect()) as conn:
        b.iid = _rid(conn, "card", b.card)
    assert b.issue[1].startswith("- ")
    b.edit("--body", "* two")
    fake.person_edit(b.iid, title=HUMAN)
    step = b.sync()
    assert step["exit"] == 0 and b.held == [], step
    assert b.local[:2] == (HUMAN, "* two") and b.issue[:2] == (HUMAN, "- two") and b.state == lo.CONFIRMED


@pytest.mark.parametrize("read_back", [True, False])
def test_a_write_linear_answers_with_success_false_is_no_baseline(b, read_back):
    """Nothing was written, so what a person writes next to the same field collides with the agent's text."""
    update, read = b.fake._IssueUpdate, b.fake._ReadBatch

    def lost(v):
        raise OSError("synthetic outage")

    def refused(v):
        if not read_back:
            b.monkeypatch.setattr(b.fake, "_ReadBatch", lost)
        return {"issueUpdate": {"success": False}}, None
    b.monkeypatch.setattr(b.fake, "_IssueUpdate", refused)
    b.edit("--title", AGENT)
    assert b.sync()["exit"] == 3 and b.issue[0] == OLD and b.held == []
    b.monkeypatch.setattr(b.fake, "_IssueUpdate", update)
    b.monkeypatch.setattr(b.fake, "_ReadBatch", read)
    assert b.sync()["exit"] == 0 and b.held == []
    assert b.local[0] == b.issue[0] == AGENT and b.state == lo.CONFIRMED


def test_an_inline_send_that_was_not_read_back_is_a_baseline_too(tmp_path, monkeypatch, all_assignees_spawnable):
    b = Board(tmp_path, monkeypatch, send="inline")
    update, read = b.fake._IssueUpdate, b.fake._Issue

    def lost(v):
        raise OSError("synthetic outage")

    def then_down(v):
        reply = update(v)
        monkeypatch.setattr(b.fake, "_Issue", lost)
        monkeypatch.setattr(b.fake, "_ReadBatch", lost)
        return reply
    batch = b.fake._ReadBatch
    monkeypatch.setattr(b.fake, "_IssueUpdate", then_down)
    b.run("edit", b.card, "--title", AGENT, "--priority", "40")
    assert b.issue[0] == AGENT and b.state == lo.PENDING
    for name, real in (("_IssueUpdate", update), ("_Issue", read), ("_ReadBatch", batch)):
        monkeypatch.setattr(b.fake, name, real)
    b.fake.person_edit(b.iid, title=OLD, priority=2)
    assert b.sync()["exit"] == 0 and b.held == []
    assert b.local == (OLD, "alpha note", 70) and b.issue == (OLD, "alpha note", 2)


@pytest.mark.parametrize("read_back", [True, False])
def test_a_person_who_restores_the_old_values_after_our_write_is_followed(b, read_back):
    """Linear accepted our write, so what it held before is a person's change like any other, also when our read-back
    failed."""
    b.edit("--title", AGENT, "--body", "alpha step", "--priority", "40")
    write, read = b.fake._write_batch, b.fake._ReadBatch

    def lost(v):
        raise OSError("synthetic outage")

    def then_person(query, v):
        b.monkeypatch.setattr(b.fake, "_write_batch", write)
        reply = write(query, v)
        assert b.issue == (AGENT, "alpha step", 3)
        b.fake.person_edit(b.iid, title=OLD, priority=2)
        if not read_back:
            b.monkeypatch.setattr(b.fake, "_ReadBatch", lost)
        return reply
    b.monkeypatch.setattr(b.fake, "_write_batch", then_person)
    assert b.sync()["exit"] == 3 and b.held == []
    b.monkeypatch.setattr(b.fake, "_ReadBatch", read)
    assert b.sync()["exit"] == 0 and b.held == []
    assert b.local == (OLD, "alpha step", 70) and b.issue == (OLD, "alpha step", 2) and b.state == lo.CONFIRMED


def test_a_priority_the_person_restores_over_a_split_receipt_is_followed(tmp_path, monkeypatch, all_assignees_spawnable):
    """The issue took the agent's body and priority and the record failed: Linear's own answer to that write is what the
    person's old priority is measured against."""
    b = Board(tmp_path, monkeypatch, split=True)
    fake, attach = b.fake, b.fake._AttachmentCreate
    monkeypatch.setattr(fake, "_stored", lambda iid: {k: fake._node(fake.issues[iid])[k] for k in (
        "id", "title", "description", "priority", "state", "team")})
    monkeypatch.setattr(fake, "_AttachmentCreate", lambda v: ({"attachmentCreate": None}, "synthetic failure"))
    b.edit("--body", LARGE_SOURCE, "--priority", "40")
    assert b.sync()["exit"] == 3 and b.issue[2] == 3 and b.held == []
    monkeypatch.setattr(fake, "_AttachmentCreate", attach)
    fake.person_edit(b.iid, priority=2)
    step = b.sync()
    assert step["exit"] == 0 and b.held == [], step
    assert b.local == (OLD, LARGE_SOURCE, 70) and b.issue == (OLD, LARGE_SOURCE, 2) and b.state == lo.CONFIRMED


@pytest.mark.parametrize("stands,title", [("agent", AGENT), ("person", OLD)])
def test_a_person_who_undoes_our_write_exactly_is_held_not_overwritten(b, stands, title):
    """Linear reads as it did before our write: a person's undo, or a read that lags. Nobody can tell, so it is held."""
    b.edit("--title", AGENT)
    write = b.fake._write_batch

    def then_undo(query, v):
        b.monkeypatch.setattr(b.fake, "_write_batch", write)
        reply = write(query, v)
        assert b.issue[0] == AGENT
        b.fake.person_edit(b.iid, title=OLD)
        for a in b.fake.issues[b.iid]["attachments"].values():     # the record reads as before too
            if "card" in a["metadata"]:
                a["metadata"]["card"]["title"] = OLD
        return reply
    b.monkeypatch.setattr(b.fake, "_write_batch", then_undo)
    for _ in range(2):
        assert b.sync()["exit"] == 3 and b.held == ["person_edit title"]
        assert (b.local[0], b.issue[0]) == (AGENT, OLD) and len(b.said()) == 1
    assert b.run("linear-release", b.card, "--stands", stands)["exit"] == 0 and b.sync()["exit"] == 0
    assert b.local[0] == b.issue[0] == title and b.held == [] and b.state == lo.CONFIRMED


def test_a_stale_read_back_loses_neither_text(b):
    b.edit("--title", AGENT, "--priority", "40")
    before, write, read = b.fake._node(b.fake.issues[b.iid]), b.fake._write_batch, b.fake._Issue

    def then_stale(query, v):
        b.monkeypatch.setattr(b.fake, "_Issue", lambda v: ({"issue": before}, None))
        return write(query, v)
    b.monkeypatch.setattr(b.fake, "_write_batch", then_stale)
    assert b.sync()["exit"] == 3 and b.held == ["person_edit title priority local=40 linear=2"] \
        and b.local == (AGENT, "alpha note", 40)
    b.monkeypatch.setattr(b.fake, "_write_batch", write)
    b.monkeypatch.setattr(b.fake, "_Issue", read)
    assert b.run("linear-release", b.card, "--stands", "agent")["exit"] == 0
    assert b.sync()["exit"] == 0 and b.held == []
    assert b.local == (AGENT, "alpha note", 40) and b.issue == (AGENT, "alpha note", 3) and b.state == lo.CONFIRMED


def test_an_agent_release_leaves_the_persons_other_field_on_a_split_receipt(tmp_path, monkeypatch, all_assignees_spawnable):
    """The issue took the agent's body and its record failed. The person changes the body (held), then the title: the
    release settles the body alone, and the next sync takes the title."""
    b = Board(tmp_path, monkeypatch, split=True)
    fake, attach = b.fake, b.fake._AttachmentCreate
    monkeypatch.setattr(fake, "_stored", lambda iid: {k: fake._node(fake.issues[iid])[k] for k in (
        "id", "title", "description", "priority", "state", "team")})
    monkeypatch.setattr(fake, "_AttachmentCreate", lambda v: ({"attachmentCreate": None}, "synthetic failure"))
    b.edit("--body", LARGE_SOURCE)
    assert b.sync()["exit"] == 3 and b.rows("SELECT COUNT(*) FROM kanban_linear_out_issue_ack") == [(1,)]
    monkeypatch.setattr(fake, "_AttachmentCreate", attach)
    fake.person_edit(b.iid, description="bravo step")
    assert b.sync()["exit"] == 3 and b.held == ["person_edit body"]
    fake.person_edit(b.iid, title=HUMAN, priority=1)
    step = b.run("linear-release", b.card, "--stands", "agent")
    assert step["exit"] == 0, step
    step = b.sync()
    assert step["exit"] == 0 and b.held == [], step
    assert b.local == (HUMAN, LARGE_SOURCE, 90) and b.issue == (HUMAN, LARGE_SOURCE, 1) and b.state == lo.CONFIRMED


def test_a_write_whose_record_did_not_land_still_merges(tmp_path, monkeypatch, all_assignees_spawnable):
    """The issue took the agent's text (too long for one request with its record) and the record failed, so what Linear
    answered then is what a person's edit is measured against: another field merges, the field just written is held."""
    b = Board(tmp_path, monkeypatch, split=True)
    fake, attach = b.fake, b.fake._AttachmentCreate
    monkeypatch.setattr(fake, "_stored", lambda iid: {k: fake._node(fake.issues[iid])[k] for k in (
        "id", "title", "description", "priority", "state", "team")})

    def without_record(body):
        monkeypatch.setattr(fake, "_AttachmentCreate", lambda v: ({"attachmentCreate": None}, "synthetic failure"))
        b.edit("--body", body)
        assert b.sync()["exit"] == 3 and b.issue[1] == body and b.held == []
        assert b.rows("SELECT COUNT(*) FROM kanban_linear_out_issue_ack") == [(1,)]
        monkeypatch.setattr(fake, "_AttachmentCreate", attach)
    without_record(LARGE_SOURCE)
    fake.person_edit(b.iid, title=HUMAN)
    step = b.sync()
    assert step["exit"] == 0 and b.held == [], step
    assert b.local[:2] == b.issue[:2] == (HUMAN, LARGE_SOURCE) and b.state == lo.CONFIRMED

    without_record(LARGE_SOURCE + " two")
    fake.person_edit(b.iid, description="bravo step")
    assert b.sync()["exit"] == 3 and b.held == ["person_edit body"] and len(b.said()) == 1
    assert (b.local[1], b.issue[1]) == (LARGE_SOURCE + " two", "bravo step")


def test_a_persons_edits_are_seen_behind_a_live_panel_of_ours(tmp_path, monkeypatch, all_assignees_spawnable):
    """A panel makes this app the last editor of the issue (t_3fe03113)."""
    b = Board(tmp_path, monkeypatch, split=True)
    cfg = kb.kanban_home() / "config.yaml"
    cfg.write_text(cfg.read_text() + PANEL)
    assert b.sync()["exit"] == 0 and any("hermes-live" in url for url in b.fake.issues[b.iid]["attachments"])
    ours = _our_comment(b)
    b.fake.person_comment_edit(ours, "their plan")                 # nothing else changed: the poll still hands it over
    b.fake._touch(b.iid)
    assert b.sync()["exit"] == 0 and b.fake.comments[ours]["body"] == "alpha comment"
    b.fake.person_comment(b.iid, CID, "bravo note")
    assert b.sync()["exit"] == 0
    b.fake.person_comment_edit(CID, "bravo note two")
    b.fake._touch(b.iid)
    assert b.sync()["exit"] == 0 and b.notes()[-1][1] == "Edited in Linear: bravo note two"
    b.edit("--body", "alpha step")
    b.fake.person_edit(b.iid, title=HUMAN)
    b.fake._touch(b.iid)
    assert b.sync()["exit"] == 0 and b.held == [] and b.local[:2] == b.issue[:2] == (HUMAN, "alpha step")
    b.edit("--title", AGENT)
    b.fake.person_edit(b.iid, title=OLD)
    b.fake._touch(b.iid)
    assert b.sync()["exit"] == 3 and b.held == ["person_edit title"] and len(b.said()) == 1


def _masks(b):
    cfg = kb.kanban_home() / "config.yaml"
    cfg.write_text(cfg.read_text() + "        withheld_texts: true\n        masked_texts: true\n")


def _masked(tmp_path, monkeypatch):
    """A split board with ``masked_texts``: Linear holds the card's first line and the mark, the board all of it."""
    b = Board(tmp_path, monkeypatch, split=True)
    _masks(b)
    b.edit("--body", SECRET_BODY)
    assert b.sync()["exit"] == 0 and b.state == lo.CONFIRMED and km.MARK in b.issue[1]
    return b


def test_a_persons_edit_beside_a_mask_merges_and_the_hidden_line_stays(tmp_path, monkeypatch, all_assignees_spawnable):
    b = _masked(tmp_path, monkeypatch)
    b.edit("--title", AGENT)
    b.fake.person_edit(b.iid, description=b.issue[1].replace("Fix the login job.", "Call Dana."))
    step = b.sync()
    assert step["exit"] == 0 and b.held == [], step
    assert b.local[:2] == (AGENT, SECRET_BODY.replace("Fix the login job.", "Call Dana.")) and b.issue[0] == AGENT
    assert "Call Dana." in b.issue[1] and b.state == lo.CONFIRMED and VALUE not in b.fake.sent_text()
    assert b.sync()["exit"] == 0 and b.held == []


def test_a_persons_title_beside_a_masked_body_is_the_only_edit(tmp_path, monkeypatch, all_assignees_spawnable):
    b = _masked(tmp_path, monkeypatch)
    sent = b.issue[1]
    b.fake.person_edit(b.iid, title=HUMAN)
    step = b.sync()
    assert step["exit"] == 0 and b.held == [] and b.state == lo.CONFIRMED, step
    assert b.local[:2] == (HUMAN, SECRET_BODY) and b.issue[:2] == (HUMAN, sent) and VALUE not in b.fake.sent_text()


def test_a_persons_edit_above_the_mark_merges_with_an_agents_behind_it(tmp_path, monkeypatch, all_assignees_spawnable):
    b = _masked(tmp_path, monkeypatch)
    b.edit("--body", SECRET_BODY + "\nalpha step")
    b.fake.person_edit(b.iid, description=b.issue[1].replace("Fix the login job.", "Call Dana."))
    step = b.sync()
    assert step["exit"] == 0 and b.held == [] and b.state == lo.CONFIRMED, step
    assert b.local[1] == SECRET_BODY.replace("Fix the login job.", "Call Dana.") + "\nalpha step"
    assert b.issue[1].startswith("Call Dana.") and km.MARK in b.issue[1] and VALUE not in b.fake.sent_text()


@pytest.mark.parametrize("mine", [("--title", AGENT), ("--body", SECRET_BODY + "\nalpha step")], ids=["merge", "collide"])
def test_a_persons_title_merges_beside_a_masked_body(tmp_path, monkeypatch, all_assignees_spawnable, mine):
    b = _masked(tmp_path, monkeypatch)
    b.edit(*mine)
    b.fake.person_edit(b.iid, title=HUMAN)
    held = mine[0] == "--title"
    assert b.sync()["exit"] == (3 if held else 0) and b.held == (["person_edit title"] if held else [])
    assert b.local[1] == (SECRET_BODY if held else mine[1]) and VALUE not in b.fake.sent_text()
    assert held or b.local[0] == b.issue[0] == HUMAN


def test_a_second_edit_beside_a_mask_while_the_title_is_held_keeps_the_hidden_line(tmp_path, monkeypatch,
                                                                                  all_assignees_spawnable):
    b = _masked(tmp_path, monkeypatch)
    b.edit("--title", AGENT)
    for old, new in (("Fix the login job.", "Call Dana."), ("Call Dana.", "Call Eve.")):
        b.fake.person_edit(b.iid, title=HUMAN, description=b.issue[1].replace(old, new))
        assert b.sync()["exit"] == 3 and b.held == ["person_edit title"]
    assert b.run("linear-release", b.card, "--stands", "person")["exit"] == 0 and b.sync()["exit"] == 0
    assert b.local[:2] == (HUMAN, SECRET_BODY.replace("Fix the login job.", "Call Eve."))
    assert VALUE not in b.fake.sent_text() and b.state == lo.CONFIRMED


def test_a_changed_mask_is_held_and_a_masked_body_both_changed_is_said_masked(tmp_path, monkeypatch, all_assignees_spawnable):
    b = _masked(tmp_path, monkeypatch)
    b.edit("--title", AGENT)
    b.fake.person_edit(b.iid, description="bravo step")            # the mark is gone: what it hid cannot be put back
    assert b.sync()["exit"] == 3 and b.held == ["person_edit body untaken"]
    assert b.local[:2] == (AGENT, SECRET_BODY) and b.issue[1] == "bravo step"
    (said,) = b.said()
    assert km.MARK in said and VALUE not in b.fake.sent_text()
    step = b.run("linear-release", b.card, "--stands", "person")
    assert step["exit"] != 0 and "mark" in step["stderr"] and b.local[1] == SECRET_BODY, step
    assert b.run("linear-release", b.card, "--stands", "agent")["exit"] == 0 and b.sync()["exit"] == 0
    assert b.local[:2] == (AGENT, SECRET_BODY) and km.MARK in b.issue[1] and b.state == lo.CONFIRMED


def test_a_collision_beside_a_changed_mask_is_held_as_a_collision(tmp_path, monkeypatch, all_assignees_spawnable):
    """Correcting the description alone would not end that hold, so its comment must not say so."""
    b = _masked(tmp_path, monkeypatch)
    b.edit("--title", AGENT)
    b.fake.person_edit(b.iid, title=HUMAN, description="bravo step")
    assert b.sync()["exit"] == 3
    (reason,), (said,) = b.held, b.said()
    assert reason.split()[:2] == ["person_edit", "title"] and "untaken" not in reason
    assert "both sides were edited" in said and "Correct that here" not in said


def test_a_mark_the_person_puts_back_ends_the_hold(tmp_path, monkeypatch, all_assignees_spawnable):
    b = _masked(tmp_path, monkeypatch)
    b.edit("--title", AGENT)
    marked = b.issue[1]
    b.fake.person_edit(b.iid, description="bravo step")
    assert b.sync()["exit"] == 3 and b.held == ["person_edit body untaken"]
    b.fake.person_edit(b.iid, description=marked.replace("Fix the", "Check the"))
    step = b.sync()
    assert step["exit"] == 0 and b.held == [] and VALUE not in b.fake.sent_text(), step
    assert b.local[:2] == (AGENT, SECRET_BODY.replace("Fix the", "Check the")) and b.issue[0] == AGENT


ABOVE = SECRET_BODY.replace("Fix the", "Check the")               # an agent's edit that Linear shows: above the mark
BEHIND = SECRET_BODY.replace("Then restart it.", "Then call Dana.")   # and one that it does not: behind the mark


@pytest.mark.parametrize("mine", [ABOVE, BEHIND], ids=["above", "behind"])
def test_a_person_release_masks_what_the_agent_wrote_while_held(tmp_path, monkeypatch, all_assignees_spawnable, mine):
    """The normal send masks that description, so it is no text that could strand."""
    b = _masked(tmp_path, monkeypatch)
    b.edit("--title", AGENT)
    b.fake.person_edit(b.iid, title=HUMAN)
    assert b.sync()["exit"] == 3 and b.held == ["person_edit title"]
    b.edit("--body", mine)
    step = b.run("linear-release", b.card, "--stands", "person")
    assert step["exit"] == 0 and b.held == [], step
    assert b.local[:2] == (HUMAN, mine) and b.issue[0] == HUMAN and b.state == lo.CONFIRMED
    assert b.issue[1] == f"{mine.partition(chr(10))[0]}\n\n{km.MARK}" and VALUE not in b.fake.sent_text()


@pytest.mark.parametrize("who", ["agent", "person"])
@pytest.mark.parametrize("marked", [False, True], ids=["never_masked", "masked_before"])
def test_a_person_release_masks_no_description_linear_has_in_full(tmp_path, monkeypatch, all_assignees_spawnable, marked, who):
    """Both sides wrote the same one while the title was held. A mask of it would make Linear's look like an edit, and the
    mark of an older one is not missing from it: neither the release nor a later edit is refused for that."""
    b = _masked(tmp_path, monkeypatch) if marked else Board(tmp_path, monkeypatch, split=True)
    if not marked:
        _masks(b)
    b.edit("--title", AGENT)
    b.fake.person_edit(b.iid, title=HUMAN)
    assert b.sync()["exit"] == 3 and b.held == ["person_edit title"]
    b.edit("--body", ABOVE)
    b.fake.person_edit(b.iid, description=ABOVE)
    step = b.run("linear-release", b.card, "--stands", "person")
    for _ in range(2):                                             # only our record on the issue waits for the filter
        assert b.held == [] and b.state == lo.PENDING and len(b.said()) == 1, step
        assert b.local[:2] == b.issue[:2] == (HUMAN, ABOVE)
        step = b.sync()
        assert step["exit"] == 3 and "secret_pattern:body" in step["stdout"], step
    if who == "agent":
        b.edit("--body", BEHIND)                                   # a new text of the agent's gets its mask
    else:
        b.fake.person_edit(b.iid, description="bravo step")
    step = b.sync()
    assert step["exit"] == 0 and b.held == [] and b.state == lo.CONFIRMED and len(b.said()) == 1, step
    assert (b.local[1], b.issue[1]) == ((BEHIND, f"Fix the login job.\n\n{km.MARK}") if who == "agent" else ("bravo step",) * 2)
    assert VALUE not in b.fake.sent_text()


def test_a_person_release_beside_an_unsent_title_leaves_a_hold_the_person_can_end(tmp_path, monkeypatch,
                                                                                  all_assignees_spawnable):
    """The same description on both sides, but the agent's title cannot leave beside it: that is still a hold."""
    b = Board(tmp_path, monkeypatch, split=True)
    _masks(b)
    b.edit("--title", AGENT, "--body", "alpha step")
    b.fake.person_edit(b.iid, description="bravo step")
    assert b.sync()["exit"] == 3 and b.held == ["person_edit body"]
    b.edit("--body", SECRET_BODY)
    b.fake.person_edit(b.iid, description=SECRET_BODY)
    b.run("linear-release", b.card, "--stands", "person")
    assert b.held == ["person_edit body untaken"] and b.local[:2] == (AGENT, SECRET_BODY)
    b.fake.person_edit(b.iid, description="bravo step")
    step = b.sync()
    assert step["exit"] == 0 and b.held == [] and VALUE not in b.fake.sent_text(), step
    assert b.local[:2] == b.issue[:2] == (AGENT, "bravo step") and b.state == lo.CONFIRMED


def test_an_agent_release_names_only_the_title_beside_a_text_a_send_would_mask(tmp_path, monkeypatch, all_assignees_spawnable):
    b = _masked(tmp_path, monkeypatch)
    _took(b, LONG, "import")
    b.edit("--body", "alpha step")
    assert b.sync()["exit"] == 3 and b.held == ["person_edit title untaken"]
    b.edit("--body", BEHIND)                                       # no mask is recorded for this one
    step = b.run("linear-release", b.card, "--stands", "agent")
    assert step["exit"] == 2 and "may not send the title" in step["stderr"] and "own" not in step["stderr"], step


def test_a_person_release_masks_no_text_of_the_persons(tmp_path, monkeypatch, all_assignees_spawnable):
    """Linear holds a title of theirs in full, and the send filter refuses it as it does without a mask."""
    b = _masked(tmp_path, monkeypatch)
    b.edit("--title", AGENT)
    b.fake.person_edit(b.iid, title=LINE)
    assert b.sync()["exit"] == 3 and b.held == ["person_edit title"]
    b.edit("--body", ABOVE)
    step = b.run("linear-release", b.card, "--stands", "person")
    assert step["exit"] == 2 and "Correct the title in Linear" in step["stderr"] and len(b.held) == 1, step
    assert b.local[0] == AGENT and b.issue[0] == LINE


def test_a_corrected_title_is_taken_beside_a_text_that_needs_a_mask_by_now(tmp_path, monkeypatch, all_assignees_spawnable):
    b = _masked(tmp_path, monkeypatch)
    b.edit("--body", SECRET_BODY.replace("Fix the", "Read the"))
    b.fake.person_edit(b.iid, title=LONG)
    assert b.sync()["exit"] == 3 and b.held == ["person_edit title untaken"]
    b.edit("--body", ABOVE)
    b.fake.person_edit(b.iid, title=HUMAN)
    step = b.sync()
    assert step["exit"] == 0 and b.held == [] and VALUE not in b.fake.sent_text(), step
    assert b.local[:2] == (HUMAN, ABOVE) and b.issue[:2] == (HUMAN, f"Check the login job.\n\n{km.MARK}")


def test_an_agents_edit_behind_the_mark_is_nothing_a_refused_title_could_strand(tmp_path, monkeypatch, all_assignees_spawnable):
    """Linear holds the same description before and after it, so the release goes through and a correction is still read."""
    b = _masked(tmp_path, monkeypatch)
    b.edit("--title", AGENT)
    b.fake.person_edit(b.iid, title=LINE)
    assert b.sync()["exit"] == 3 and b.held == ["person_edit title"]
    b.edit("--body", BEHIND)
    b.run("linear-release", b.card, "--stands", "person")
    assert b.held == [] and b.local[:2] == (LINE, BEHIND) and b.issue[0] == LINE
    b.fake.person_edit(b.iid, title=HUMAN)
    step = b.sync()
    assert step["exit"] == 0 and b.held == [] and b.state == lo.CONFIRMED and VALUE not in b.fake.sent_text(), step
    assert b.local[:2] == (HUMAN, BEHIND) and b.issue[:2] == (HUMAN, f"Fix the login job.\n\n{km.MARK}")


def test_our_masked_comment_is_put_back_masked(tmp_path, monkeypatch, all_assignees_spawnable):
    b = _masked(tmp_path, monkeypatch)
    assert b.run("comment", b.card, SECRET_BODY)["exit"] == 0 and b.sync()["exit"] == 0
    cid, sent = next((c["id"], c["body"]) for c in b.fake.comments.values() if km.MARK in c["body"])
    b.fake.person_comment_edit(cid, "their plan")
    assert b.sync()["exit"] == 0 and b.fake.comments[cid]["body"] == sent and VALUE not in b.fake.sent_text()
    b.fake.person_comment_edit(cid, "their plan B")
    b.fake.fail_alias["CommentUpdate"] = "Rate limit exceeded"
    assert b.sync()["exit"] == 3
    b.fake.person_comment_delete(cid)
    assert b.sync()["exit"] == 0 and b.state == lo.CONFIRMED       # deleted before it was put back


def test_a_board_write_while_a_persons_edit_is_taken_is_not_overwritten(b):
    b.edit("--body", "alpha step")
    b.fake.person_edit(b.iid, title=HUMAN)
    real = kb.edit_task

    def raced(conn, card, **kw):
        b.monkeypatch.setattr(kb, "edit_task", real)
        with contextlib.closing(kb.connect()) as other:
            real(other, card, title=AGENT)
        return real(conn, card, **kw)
    b.monkeypatch.setattr(kb, "edit_task", raced)
    step = b.sync()
    assert step["exit"] == 3 and person.MOVED in step["stdout"], step
    assert b.local[0] == AGENT and b.issue[0] == HUMAN and b.held == []
    assert b.sync()["exit"] == 3 and b.held == ["person_edit title"]   # by now a true collision


def test_a_text_the_board_refuses_is_held_not_dropped(b):
    b.edit("--body", "alpha step")
    b.fake.person_edit(b.iid, title=HUMAN)

    def refuse(*a, **kw):
        raise ValueError("synthetic rule")
    b.monkeypatch.setattr(kb, "edit_task", refuse)
    for _ in range(2):                                             # asked again by each sync, said once
        assert b.sync()["exit"] == 3 and b.held == ["person_edit title untaken"] and len(b.said()) == 1
        assert (b.local[0], b.issue[0]) == (OLD, HUMAN)


def test_a_persons_title_the_send_filter_refuses_is_held_and_its_correction_merges(b):
    """Taken into the card, it would keep the agent's description from ever leaving, with no hold that says so."""
    title = LINE if b.split else "Quarterly plan for Dana"
    b.edit("--body", "alpha step")
    b.fake.person_edit(b.iid, title=title)
    assert b.sync()["exit"] == 3 and b.held == ["person_edit title untaken"] and b.state == lo.CONFLICT
    assert (b.local[:2], b.issue[:2]) == ((OLD, "alpha step"), (title, "alpha note"))
    (said,) = b.said()
    assert "linear-release" in said and title not in said and "Correct that here" in said
    b.fake.person_edit(b.iid, title=HUMAN)                          # the person takes the refused words out
    assert b.run("linear-release", b.card, "--stands", "person")["exit"] == 0 and b.sync()["exit"] == 0
    assert b.local[:2] == b.issue[:2] == (HUMAN, "alpha step") and b.state == lo.CONFIRMED


LONG = " ".join(["alpha"] * 101)                                   # 605 characters: the send filter refuses that title


def test_a_person_release_that_would_strand_the_agents_text_is_refused(b):
    """Released, the card would carry a title it may not send beside a description that is still to go: neither could leave
    and no later edit in Linear would be read."""
    b.edit("--body", "alpha step")
    b.fake.person_edit(b.iid, title=LONG)
    assert b.sync()["exit"] == 3
    step = b.run("linear-release", b.card, "--stands", "person")
    assert step["exit"] == 2 and "Correct the title in Linear" in step["stderr"] and "--stands agent" in step["stderr"], step
    assert b.state == lo.CONFLICT and (b.local[:2], b.issue[:2]) == ((OLD, "alpha step"), (LONG, "alpha note"))
    assert b.run("linear-release", b.card, "--stands", "agent")["exit"] == 0 and b.sync()["exit"] == 0
    assert b.local[:2] == b.issue[:2] == (OLD, "alpha step") and b.state == lo.CONFIRMED


@pytest.mark.parametrize("released", [False, True])
@pytest.mark.parametrize("title", [HUMAN, OLD])                    # another one, or the old one back
def test_a_corrected_title_ends_the_hold_at_the_next_sync(b, title, released):
    b.edit("--body", "alpha step")
    b.fake.person_edit(b.iid, title=LONG)
    assert b.sync()["exit"] == 3
    if released:
        assert b.run("linear-release", b.card, "--stands", "person")["exit"] == 2
    b.fake.person_edit(b.iid, title=LONG + " bravo")                # still one the board may not send
    n = len(b.fake.http)
    assert b.sync()["exit"] == 3 and len(b.held) == len(b.said()) == 1
    assert b.fake.http[n:] == ["Viewer", "Issues", "ReadBatch"]
    b.fake.person_edit(b.iid, title=title)
    step = b.sync()
    assert step["exit"] == 0 and b.held == [] and len(b.said()) == 1, step
    assert b.local[:2] == b.issue[:2] == (title, "alpha step") and b.state == lo.CONFIRMED
    assert b.run("claim", b.card)["exit"] == 0


def test_a_failed_look_at_a_corrected_title_leaves_the_hold(b):
    b.edit("--body", "alpha step")
    b.fake.person_edit(b.iid, title=LONG)
    assert b.sync()["exit"] == 3
    b.fake.person_edit(b.iid, title=HUMAN)
    b.fake.lose.add("ReadBatch")
    step = b.sync()
    assert step["exit"] == 3 and "poll: pages=1" in step["stdout"], step   # the poll itself was good
    assert b.held == ["person_edit title untaken"] and b.local[:2] == (OLD, "alpha step")
    assert b.sync()["exit"] == 0 and b.local[:2] == b.issue[:2] == (HUMAN, "alpha step")


def test_the_look_at_a_corrected_title_leaves_the_reserve_of_the_quota(b):
    clock = Clock.install(b.monkeypatch)
    b.edit("--body", "alpha step")
    b.fake.person_edit(b.iid, title=LONG)
    assert b.sync()["exit"] == 3
    b.fake.person_edit(b.iid, title=HUMAN)
    b.fake.drain(511)                                              # the poll may still go, the request after it not
    n = len(b.fake.http)
    assert b.sync()["exit"] == 3 and b.fake.http[n:] == ["Viewer", "Issues"] and len(b.held) == 1
    clock.sleep(60)
    assert b.sync()["exit"] == 0 and b.local[:2] == b.issue[:2] == (HUMAN, "alpha step")


def test_a_dry_run_takes_a_corrected_title_as_the_real_sync_does(b):
    b.edit("--body", "alpha step")
    b.fake.person_edit(b.iid, title=LONG)
    assert b.sync()["exit"] == 3
    b.fake.person_edit(b.iid, title=HUMAN)
    step = b.run("linear-sync", "--dry-run")
    assert step["exit"] == 0 and "would send cards=1 comments=0" in step["stdout"], step
    assert len(b.held) == 1 and (b.local[:2], b.issue[:2]) == ((OLD, "alpha step"), (HUMAN, "alpha note"))
    assert b.sync()["exit"] == 0 and b.held == []


def test_an_untaken_title_whose_issue_is_also_moved_is_still_taken_once_corrected(b):
    """While the issue's status is off the card's, its texts are not merged: the hold keeps its reason and its one comment."""
    b.edit("--body", "alpha step")
    b.fake.person_edit(b.iid, title=LONG)
    assert b.sync()["exit"] == 3
    before = b.fake.issues[b.iid]["state"]
    b.fake.person_edit(b.iid, state="state-done")
    for _ in range(2):
        assert b.sync()["exit"] == 3 and b.held == ["person_edit title untaken"] and len(b.said()) == 1
    b.fake.person_edit(b.iid, title=HUMAN, state=before)
    step = b.sync()
    assert step["exit"] == 0 and b.held == [] and b.local[:2] == b.issue[:2] == (HUMAN, "alpha step"), step


def test_corrected_titles_of_more_than_one_batch_are_all_taken(b):
    second = _id(b.run("create", "alpha card two", "--assignee", "lane-a", "--not-a-duplicate", "test", "--json"))
    assert b.sync()["exit"] == 0
    with contextlib.closing(kb.connect()) as conn:
        issues = b.iid, _rid(conn, "card", second)
    for card, iid in zip((b.card, second), issues):
        assert b.run("edit", card, "--body", "alpha step")["exit"] == 0
        b.fake.person_edit(iid, title=LONG)
    assert b.sync()["exit"] == 3 and len(b.held) == 2
    for iid in issues:
        b.fake.person_edit(iid, title=HUMAN)
    b.monkeypatch.setattr(lt.LinearTransport, "batch_size", lambda self: 1)
    step = b.run("linear-sync", "--dry-run")
    assert step["exit"] == 0 and "would send cards=2 comments=0" in step["stdout"], step
    assert b.sync()["exit"] == 0 and b.held == [] and [b.fake.issues[i]["title"] for i in issues] == [HUMAN, HUMAN]


def test_a_move_we_undo_does_not_hold_the_card_anew_at_every_sync(tmp_path, monkeypatch, all_assignees_spawnable):
    """``person_moves: []``: the move of somebody not listed is undone by our next write, which the title keeps in. That
    write is ours, nothing to settle with the person: one hold comment, however many syncs."""
    b = Board(tmp_path, monkeypatch, split=True)
    cfg = kb.kanban_home() / "config.yaml"
    cfg.write_text(cfg.read_text() + "        person_moves: []\n")
    _took(b, LINE, "import")
    b.edit("--body", "alpha step")
    assert b.sync()["exit"] == 3 and b.held == ["person_edit title untaken"] and len(b.said()) == 1
    b.fake.person_edit(b.iid, description="alpha step", state="state-done")
    for _ in range(4):
        assert b.sync()["exit"] == 3 and len(b.said()) == 1
    b.fake.person_edit(b.iid, title=HUMAN)
    b.sync()
    assert b.sync()["exit"] == 0 and b.held == [] and b.state == lo.CONFIRMED and len(b.said()) == 1


def _took(b, title, how):
    """The card has the person's ``title``, which this board may not send, and nothing of the agent's is unsent."""
    if how == "release":
        b.edit("--title", AGENT)
    b.fake.person_edit(b.iid, title=title)
    b.sync()
    if how == "release":
        b.run("linear-release", b.card, "--stands", "person")
    assert b.held == [] and b.local[0] == b.issue[0] == title


@pytest.mark.parametrize("how", ["import", "release"])
@pytest.mark.parametrize("title", [HUMAN, OLD])
def test_an_agents_text_beside_a_title_taken_before_it_is_held_until_that_is_corrected(b, title, how):
    """The other order: the refused title is on the card already when the agent changes the description."""
    _took(b, LONG, how)
    before = len(b.said())                                         # the release ended a hold of its own
    b.edit("--body", "alpha step")
    for _ in range(2):
        n = len(b.fake.http)
        step = b.sync()
        assert step["exit"] == 3 and b.held == ["person_edit title untaken"] and b.state == lo.CONFLICT, step
        assert len(b.said()) == before + 1 and (b.local[:2], b.issue[:2]) == ((LONG, "alpha step"), (LONG, "alpha note"))
    assert b.fake.http[n:] == ["Viewer", "Issues", "ReadBatch"]     # held, it costs what any such hold does
    said = b.said()[-1]
    assert "Correct that here" in said and f"`hermes kanban edit {b.card} --title ...`" in said and "agent`" not in said
    b.fake.person_edit(b.iid, title=LONG + " bravo")                # still one the board may not send
    assert b.sync()["exit"] == 3 and b.held == ["person_edit title untaken"]
    b.fake.person_edit(b.iid, title=title)
    step = b.sync()
    assert step["exit"] == 0 and b.held == [] and len(b.said()) == before + 1, step
    assert b.local[:2] == b.issue[:2] == (title, "alpha step") and b.state == lo.CONFIRMED
    assert b.run("claim", b.card)["exit"] == 0


@pytest.mark.parametrize("verb", ["linear-sync", "claim"])
def test_a_title_corrected_before_the_agents_text_was_held_merges_at_once(b, verb):
    _took(b, LONG, "import")
    b.edit("--body", "alpha step")
    b.fake.person_edit(b.iid, title=HUMAN)
    step = b.sync() if verb == "linear-sync" else b.run("claim", b.card)
    assert step["exit"] == 0 and b.held == [] and b.said() == [], step
    assert b.local[:2] == b.issue[:2] == (HUMAN, "alpha step")


def test_a_description_the_board_may_not_send_holds_the_agents_title_too(b):
    body = LINE if b.split else "Quarterly plan for Dana"
    b.fake.person_edit(b.iid, description=body)
    b.sync()
    assert b.held == [] and b.local[1] == body
    b.edit("--title", AGENT)
    assert b.sync()["exit"] == 3 and b.held == ["person_edit body untaken"] and body not in b.said()[0]
    b.fake.person_edit(b.iid, description="bravo step")
    assert b.sync()["exit"] == 0 and b.local[:2] == b.issue[:2] == (AGENT, "bravo step")


def test_a_release_cannot_settle_a_title_both_sides_have(b):
    """Neither side has another text to let stand: released, the next sync would only hold the card again."""
    _took(b, LONG, "import")
    b.edit("--body", "alpha step")
    assert b.sync()["exit"] == 3
    for stands in ("person", "agent"):
        step = b.run("linear-release", b.card, "--stands", stands)
        assert step["exit"] == 2 and "Correct it in Linear" in step["stderr"] and len(b.held) == 1, step
    b.edit("--title", AGENT)                                       # the other way out it names
    step = b.sync()
    assert step["exit"] == 0 and b.held == [] and b.local[:2] == b.issue[:2] == (AGENT, "alpha step"), step


def test_a_collision_both_sides_settled_on_a_title_the_board_may_not_send_can_be_released(b):
    """Nothing is left to choose there, so the release ends it; what then holds the card ends with a correction."""
    b.edit("--title", AGENT, "--body", "alpha step")
    b.fake.person_edit(b.iid, title=LONG)
    assert b.sync()["exit"] == 3 and b.held == ["person_edit title"]
    b.edit("--title", LONG)
    b.run("linear-release", b.card, "--stands", "person")
    assert b.held == ["person_edit title untaken"] and (b.local[:2], b.issue[:2]) == ((LONG, "alpha step"), (LONG, "alpha note"))
    b.fake.person_edit(b.iid, title=HUMAN)
    step = b.sync()
    assert step["exit"] == 0 and b.held == [] and b.local[:2] == b.issue[:2] == (HUMAN, "alpha step"), step


def test_an_agent_release_stays_open_beside_a_text_of_the_boards_own(b):
    """The person's title is not on the card, so there is one to release; the description is changed on the board."""
    b.edit("--body", "alpha step")
    b.fake.person_edit(b.iid, title=LONG)
    assert b.sync()["exit"] == 3 and b.held == ["person_edit title untaken"]
    b.edit("--body", LINE if b.split else "Quarterly plan for Dana")
    assert b.run("linear-release", b.card, "--stands", "agent")["exit"] == 0 and b.held == []
    b.edit("--body", "alpha step")
    assert b.sync()["exit"] == 0 and b.local[:2] == b.issue[:2] == (OLD, "alpha step")


def test_an_agent_who_takes_its_text_back_beside_a_refused_title_is_not_held(b):
    _took(b, LONG, "import")
    b.edit("--body", "alpha step")
    assert b.sync()["exit"] == 3
    b.edit("--body", "alpha note")
    step = b.sync()
    assert b.held == [] and step["exit"] == (3 if b.split else 0), step   # a split board may not write its record either
    b.edit("--priority", "10")
    b.fake.person_edit(b.iid, title=HUMAN)
    assert b.sync()["exit"] == 0 and b.local == (HUMAN, "alpha note", 10) and b.issue == (HUMAN, "alpha note", 4)


@pytest.mark.parametrize("before", [True, False])
def test_a_description_both_changed_beside_a_refused_title_is_a_collision(b, before):
    """Correcting the title alone would not end that hold, so it does not say so."""
    _took(b, LONG, "import")
    b.edit("--body", "alpha step")
    if not before:
        assert b.sync()["exit"] == 3 and b.held == ["person_edit title untaken"]
    b.fake.person_edit(b.iid, description="bravo step")
    for _ in range(2):
        assert b.sync()["exit"] == 3 and b.held == ["person_edit body"] and len(b.said()) == (1 if before else 2)
    assert b.run("linear-release", b.card, "--stands", "agent")["exit"] == 0
    assert b.sync()["exit"] == 3 and b.held == ["person_edit title untaken"]
    b.fake.person_edit(b.iid, title=HUMAN)
    assert b.sync()["exit"] == 0 and b.local[:2] == b.issue[:2] == (HUMAN, "alpha step")


def test_a_text_of_the_boards_own_that_may_not_leave_is_named_before_the_persons(b):
    """No correction in Linear helps while the board's own description is refused as well."""
    _took(b, LONG, "import")
    b.edit("--body", LINE if b.split else "Quarterly plan for Dana")
    step = b.sync()
    assert step["exit"] == 3 and b.held == [] and ":body" in step["stdout"] and ":title" not in step["stdout"], step
    b.edit("--body", "alpha step")
    assert b.sync()["exit"] == 3 and b.held == ["person_edit title untaken"]
    b.edit("--body", LINE if b.split else "Quarterly plan for Dana")
    b.fake.person_edit(b.iid, title=HUMAN)
    for _ in range(2):
        step = b.sync()
    assert b.held == [] and b.local[0] == HUMAN and ":body" in step["stdout"], step
    b.edit("--body", "alpha step")
    assert b.sync()["exit"] == 0 and b.local[:2] == b.issue[:2] == (HUMAN, "alpha step")


def test_the_persons_priority_is_taken_beside_a_refused_title(b):
    _took(b, LONG, "import")
    b.edit("--body", "alpha step", "--priority", "40")
    b.fake.person_edit(b.iid, priority=1)
    assert b.sync()["exit"] == 3 and b.held == ["person_edit title untaken"] and b.local[2] == 90


def test_an_issue_that_is_gone_is_not_made_again_with_a_refused_title(b):
    _took(b, LONG, "import")
    b.edit("--body", "alpha step")
    b.fake.purge(b.iid)
    step = b.sync()
    assert step["exit"] == 3 and b.held == [] and ":title" in step["stdout"] and b.iid not in b.fake.issues, step


def test_an_inline_board_holds_it_at_the_verb(tmp_path, monkeypatch, all_assignees_spawnable):
    b = Board(tmp_path, monkeypatch, send="inline")
    _took(b, LONG, "import")
    b.run("edit", b.card, "--body", "alpha step")
    assert b.held == ["person_edit title untaken"] and b.issue[:2] == (LONG, "alpha note")
    b.fake.person_edit(b.iid, title=HUMAN)
    assert b.sync()["exit"] == 0 and b.local[:2] == b.issue[:2] == (HUMAN, "alpha step")


def test_a_dry_run_says_the_same_of_a_title_taken_before(b):
    _took(b, LONG, "import")
    b.edit("--body", "alpha step")
    step = b.run("linear-sync", "--dry-run")
    assert step["exit"] == 3 and "would send cards=0" in step["stdout"] and b.held == [] and b.said() == [], step
    assert "(mutating requests=1)" in step["stdout"], step          # the hold's comment
    assert b.sync()["exit"] == 3 and len(b.said()) == 1


def test_an_untaken_hold_ends_when_the_person_writes_what_the_board_has(b):
    b.edit("--body", "alpha step")
    b.fake.person_edit(b.iid, title=LONG)
    assert b.sync()["exit"] == 3 and b.held == ["person_edit title untaken"]
    b.fake.person_edit(b.iid, title=OLD, description="alpha step")
    step = b.sync()
    assert step["exit"] == 0 and b.held == [] and b.state == lo.CONFIRMED, step
    assert b.local[:2] == b.issue[:2] == (OLD, "alpha step")


def test_an_untaken_hold_ends_when_the_texts_agree_though_the_record_may_not_be_written(tmp_path, monkeypatch,
                                                                                         all_assignees_spawnable):
    """A split board has a record of its own on the issue, with both texts in it. The title keeps that from being written,
    but no text is left for the person to settle: the card is pending, as without the key."""
    b = Board(tmp_path, monkeypatch, split=True)
    _took(b, LINE, "import")
    b.edit("--body", "alpha step")
    assert b.sync()["exit"] == 3 and b.held == ["person_edit title untaken"] and len(b.said()) == 1
    b.fake.person_edit(b.iid, description="alpha step")
    for _ in range(2):
        step = b.sync()
        assert step["exit"] == 3 and b.held == [] and b.state == lo.PENDING and "secret_pattern:title" in step["stdout"], step
    assert b.local[:2] == b.issue[:2] == (LINE, "alpha step") and len(b.said()) == 1 and b.sent("IssueUpdate") == []
    b.edit("--body", "alpha third")                                # a text to send again: held again
    assert b.sync()["exit"] == 3 and b.held == ["person_edit title untaken"] and b.issue[1] == "alpha step"
    b.fake.person_edit(b.iid, description="alpha third")
    assert b.sync()["exit"] == 3 and b.held == []
    b.fake.person_edit(b.iid, title=HUMAN)                         # and the correction is still read
    step = b.sync()
    assert step["exit"] == 0 and b.held == [] and b.state == lo.CONFIRMED, step
    assert b.local[:2] == b.issue[:2] == (HUMAN, "alpha third")


def test_a_text_taken_back_beside_a_title_a_new_rule_refuses_is_confirmed(tmp_path, monkeypatch, all_assignees_spawnable):
    """Linear has all of the card then, our record too: nothing is left to send, whatever the filter says of the title."""
    b = Board(tmp_path, monkeypatch, split=True)
    b.edit("--title", "hot card")
    assert b.sync()["exit"] == 0 and b.state == lo.CONFIRMED
    monkeypatch.setattr("agent.redact.egress_rules", lambda text: ("assignment",) if "hot" in text else ())
    b.edit("--body", "alpha step")
    assert b.sync()["exit"] == 3 and b.held == ["person_edit title untaken"]
    b.edit("--body", "alpha note")
    step = b.sync()
    assert b.held == [] and b.state == lo.CONFIRMED, step


def test_texts_that_agree_beside_a_moved_issue_are_held_for_the_move(tmp_path, monkeypatch, all_assignees_spawnable):
    """The hold on the title ends, the one for the status the person set does not go unsaid."""
    b = Board(tmp_path, monkeypatch, split=True)
    _took(b, LINE, "import")
    b.edit("--body", "alpha step")
    assert b.sync()["exit"] == 3 and b.held == ["person_edit title untaken"]
    before = b.fake.issues[b.iid]["state"]
    b.fake.person_edit(b.iid, description="alpha step", state="state-done")
    for _ in range(2):
        assert b.sync()["exit"] == 3 and b.held == ["status_request local=ready linear=Done"]
    b.fake.person_edit(b.iid, title=HUMAN, state=before)
    step = b.sync()
    assert step["exit"] == 0 and b.held == [] and b.local[:2] == b.issue[:2] == (HUMAN, "alpha step"), step


def test_an_untaken_hold_stays_while_the_secret_stores_cannot_be_read(tmp_path, monkeypatch, all_assignees_spawnable):
    """That says nothing of the title. Ended then, the card would be held anew, with one more comment, each time."""
    b = Board(tmp_path, monkeypatch, split=True)                   # a plain board sends no text these are asked about
    _took(b, LONG, "import")
    b.edit("--body", "alpha step")
    assert b.sync()["exit"] == 3 and b.held == ["person_edit title untaken"]
    for title in (LONG, LONG, HUMAN):
        b.fake.person_edit(b.iid, title=title)
        with monkeypatch.context() as m:
            m.setattr("agent.redact.known_secret_classes", lambda text: None)
            assert b.sync()["exit"] == 3 and b.held == ["person_edit title untaken"]
        step = b.sync()
        assert len(b.said()) == 1 and step["exit"] == (0 if title == HUMAN else 3), step
    assert b.held == [] and b.local[:2] == b.issue[:2] == (HUMAN, "alpha step")


def test_a_true_collision_does_not_end_by_itself(b):
    """Both changed the title, so a later edit of the person's settles nothing, also when the first one was too long. One read
    of all held cards looks whether both sides have the same by now."""
    b.edit("--title", AGENT, "--body", "alpha step")
    b.fake.person_edit(b.iid, title=LONG)
    assert b.sync()["exit"] == 3 and b.held == ["person_edit title"]
    step = b.run("linear-release", b.card, "--stands", "person")
    assert step["exit"] == 2 and "Correct the title in Linear" in step["stderr"], step
    b.fake.person_edit(b.iid, title=HUMAN)
    n = len(b.fake.http)
    assert b.sync()["exit"] == 3 and b.held == ["person_edit title"] and b.fake.http[n:] == [
        "Viewer", "Issues", "ReadBatch"]
    assert b.run("linear-release", b.card, "--stands", "person")["exit"] == 0
    assert b.local[:2] == b.issue[:2] == (HUMAN, "alpha step") and b.state == lo.CONFIRMED


def test_an_agent_who_edits_the_untaken_title_too_makes_it_a_collision(b):
    b.edit("--body", "alpha step")
    b.fake.person_edit(b.iid, title=LONG)
    assert b.sync()["exit"] == 3
    b.edit("--title", AGENT)
    b.fake.person_edit(b.iid, title=HUMAN)
    for _ in range(2):                                             # said anew, once: a correction no longer ends it
        assert b.sync()["exit"] == 3 and b.held == ["person_edit title"] and len(b.said()) == 2
    assert sum("both sides were edited" in said for said in b.said()) == 1
    assert (b.local[:2], b.issue[:2]) == ((AGENT, "alpha step"), (HUMAN, "alpha note"))
    assert b.run("linear-release", b.card, "--stands", "person")["exit"] == 0
    assert b.local[:2] == b.issue[:2] == (HUMAN, "alpha step") and b.state == lo.CONFIRMED


def test_a_person_release_with_no_text_of_the_agents_left_takes_any_title(b):
    b.edit("--title", AGENT)
    b.fake.person_edit(b.iid, title=LONG)
    assert b.sync()["exit"] == 3
    b.run("linear-release", b.card, "--stands", "person")
    assert b.held == [] and b.local[0] == b.issue[0] == LONG
    b.fake.person_edit(b.iid, title=HUMAN)                          # and is not stuck with it
    assert b.sync()["exit"] == 0 and b.local[0] == b.issue[0] == HUMAN and b.state == lo.CONFIRMED


def test_a_person_release_beside_a_board_text_that_may_not_leave_names_that_text(b):
    b.edit("--title", AGENT)
    b.fake.person_edit(b.iid, title=HUMAN)
    assert b.sync()["exit"] == 3
    b.edit("--body", LINE if b.split else "Quarterly plan for Dana")
    step = b.run("linear-release", b.card, "--stands", "person")
    assert step["exit"] == 2 and "the board's own description" in step["stderr"] and len(b.held) == 1, step
    b.edit("--body", "alpha step")
    assert b.run("linear-release", b.card, "--stands", "person")["exit"] == 0
    assert b.local[:2] == b.issue[:2] == (HUMAN, "alpha step") and b.state == lo.CONFIRMED


def test_a_title_the_send_filter_refuses_beside_a_priority_edit_is_taken(b):
    """No text of ours is unsent, so none is sent and the filter has nothing to refuse."""
    title = LINE if b.split else "Quarterly plan for Dana"
    b.edit("--priority", "40")
    b.fake.person_edit(b.iid, title=title)
    step = b.sync()
    assert b.held == [] and b.local[0] == b.issue[0] == title, step


def test_the_claim_door_merges_too(b):
    b.edit("--body", "alpha step")
    b.fake.person_edit(b.iid, title=HUMAN)
    step = b.run("claim", b.card)
    assert step["exit"] == 0 and b.held == [], step
    assert b.local[:2] == b.issue[:2] == (HUMAN, "alpha step")


def test_an_issue_the_person_created_merges_like_any_other(tmp_path, monkeypatch, all_assignees_spawnable):
    fake = FakeLinear()
    _inject(monkeypatch, fake)
    _native_board(tmp_path, monkeypatch, creators=[PERSON])
    cfg = kb.kanban_home() / "config.yaml"
    cfg.write_text(cfg.read_text() + "        send: deferred\n" + KEY)
    _native(fake, title=OLD, description="alpha note")
    assert cli("linear-sync")["exit"] == 0
    with contextlib.closing(kb.connect()) as conn:
        card = _candidate(conn)
    b = Board.__new__(Board)
    b.fake, b.card, b.iid, b.start, b.split = fake, card, NATIVE, 0, False
    b.edit("--title", AGENT, "--priority", "40")
    fake.person_edit(NATIVE, description="bravo step", priority=1)
    step = b.sync()
    assert step["exit"] == 0 and b.held == [] and b.said() == [], step
    assert b.local == (AGENT, "bravo step", 90) and b.issue == (AGENT, "bravo step", 1) and b.state == lo.CONFIRMED
    b.edit("--title", "alpha card three")
    fake.person_edit(NATIVE, title=HUMAN)
    assert b.sync()["exit"] == 3 and b.held == ["person_edit title"] and len(b.said()) == 1
    assert b.run("linear-release", card, "--stands", "person")["exit"] == 0 and b.sync()["exit"] == 0
    assert b.local[0] == b.issue[0] == HUMAN and b.state == lo.CONFIRMED


def test_a_refused_status_move_does_not_stop_the_merge(tmp_path, monkeypatch, all_assignees_spawnable):
    """With ``person_moves`` too: the move of somebody who is not listed is undone, their title still stands."""
    b = Board(tmp_path, monkeypatch, split=True)
    cfg = kb.kanban_home() / "config.yaml"
    cfg.write_text(cfg.read_text() + "        person_moves: []\n")
    state = b.fake.issues[b.iid]["state"]
    b.edit("--body", "alpha step")
    b.fake.person_edit(b.iid, title=HUMAN, state="state-done")
    step = b.sync()
    assert b.held == [] and b.said() == [], step
    assert b.local[:2] == b.issue[:2] == (HUMAN, "alpha step") and b.fake.issues[b.iid]["state"] == state, step


# --- 2. priority ------------------------------------------------------------------------------------------------------

def test_the_persons_priority_wins_and_the_event_has_both(b):
    b.edit("--priority", "40", "--title", AGENT)
    b.fake.person_edit(b.iid, priority=1)
    assert b.sync()["exit"] == 0 and b.held == []
    assert b.local == (AGENT, "alpha note", 90) and b.issue == (AGENT, "alpha note", 1)
    assert b.events("linear_priority_kept") == [({"person": 90, "agent": 40}, None)]
    b.edit("--priority", "10")                                     # a later change on the board goes out as ever
    assert b.sync()["exit"] == 0 and b.issue[2] == 4


@pytest.mark.parametrize("verb", ["linear-sync", "claim"])
def test_a_priority_only_the_person_changed_is_taken_in_the_same_step(b, verb):
    b.edit("--title", AGENT)
    b.fake.person_edit(b.iid, priority=1)
    step = b.sync() if verb == "linear-sync" else b.run("claim", b.card)
    assert step["exit"] == 0 and b.held == [], step
    assert b.local == (AGENT, "alpha note", 90) and b.issue == (AGENT, "alpha note", 1)
    assert b.events("linear_priority_kept") == []                  # the agent had not touched it


def test_a_claim_takes_the_persons_priority_when_the_texts_already_agree(b):
    b.edit("--title", HUMAN)
    b.fake.person_edit(b.iid, title=HUMAN, priority=1)
    step = b.run("claim", b.card)
    assert step["exit"] == 0 and b.held == [], step
    assert b.local == (HUMAN, "alpha note", 90) and b.issue == (HUMAN, "alpha note", 1)


# --- 3. a hold is said in Linear --------------------------------------------------------------------------------------

def test_a_hold_is_said_once_on_the_issue_with_the_way_out(b):
    b.edit("--title", AGENT)
    b.fake.person_edit(b.iid, title=HUMAN)
    for _ in range(3):
        assert b.sync()["exit"] == 3
    (said,) = b.said()
    assert "The title here in Linear and on the kanban board are not the same" in said and AGENT in said
    for stands in ("person", "agent"):
        assert f"`hermes kanban linear-release {b.card} --stands {stands}`" in said
    assert b.notes() == []                                         # our own words never come back as a person's

    assert b.run("linear-release", b.card, "--stands", "agent")["exit"] == 0 and b.sync()["exit"] == 0
    b.edit("--title", "alpha card three")
    b.fake.person_edit(b.iid, title="bravo card two")
    assert b.sync()["exit"] == 3 and len(b.said()) == 2            # another hold, another comment


@pytest.mark.parametrize("landed", [True, False])
def test_a_hold_whose_comment_got_no_reply_is_said_again_under_the_same_id(b, landed):
    b.edit("--title", AGENT)
    b.fake.person_edit(b.iid, title=HUMAN)
    if landed:
        b.fake.lose.add("CommentCreate")
    else:
        real = b.fake._CommentCreate

        def down(v):
            b.monkeypatch.setattr(b.fake, "_CommentCreate", real)
            raise OSError("synthetic outage")
        b.monkeypatch.setattr(b.fake, "_CommentCreate", down)
    assert b.sync()["exit"] == 3 and len(b.said()) == landed
    assert b.sync()["exit"] == 3 and b.sync()["exit"] == 3 and len(b.said()) == 1
    ids = {v["input"]["id"] for v in b.sent("CommentCreate")}
    assert len(ids) == 1 and len(b.sent("CommentCreate")) == 2


def test_a_board_text_that_may_not_leave_is_not_in_the_comment(b):
    b.edit("--title", AGENT)
    b.fake.person_edit(b.iid, title=HUMAN)
    b.monkeypatch.setattr(person, "_SHOWN", 5)
    real = lo._refusal
    b.monkeypatch.setattr(lo, "_refusal", lambda conn, tr, rev: "refused" if rev.generation == 0 else real(conn, tr, rev))
    assert b.sync()["exit"] == 3
    (said,) = b.said()
    assert "alpha" not in said and "linear-release" in said


def test_a_text_only_linear_may_hold_is_not_in_the_comment(tmp_path, monkeypatch, all_assignees_spawnable):
    """A title that came from Linear stands on the card although this board may not send it. A comment is a send."""
    b = Board(tmp_path, monkeypatch)
    b.fake.person_edit(b.iid, title="Quarterly plan for Dana")
    assert b.sync()["exit"] == 0 and b.local[0] == "Quarterly plan for Dana"
    b.edit("--title", AGENT)
    b.fake.person_edit(b.iid, title=HUMAN)
    real = b.fake._CommentCreate

    def down(v):
        raise OSError("synthetic outage")
    monkeypatch.setattr(b.fake, "_CommentCreate", down)
    assert b.sync()["exit"] == 3 and b.held == ["person_edit title"] and b.said() == []
    monkeypatch.setattr(b.fake, "_CommentCreate", real)
    b.edit("--title", "Quarterly plan for Dana")
    assert b.sync()["exit"] == 3
    (said,) = b.said()
    assert "Dana" not in said and "linear-release" in said


def _error(message, code, field):
    return {"message": message, "path": [field], "extensions": {"code": code}}


@pytest.mark.parametrize("message,code", [("synthetic refusal", "FORBIDDEN"), (TOO_MANY, None)], ids=["permission", "full"])
def test_a_hold_comment_linear_refuses_is_tried_again_only_with_another_text(b, message, code):
    b.edit("--title", AGENT)
    b.fake.person_edit(b.iid, title=HUMAN)
    real = b.fake._CommentCreate
    b.monkeypatch.setattr(b.fake, "_CommentCreate", lambda v: (
        {"commentCreate": None}, _error(message, code, "commentCreate")))
    assert b.sync()["exit"] == 3 and b.said() == [] and len(b.sent("CommentCreate")) == 1
    n = len(b.fake.http)
    for _ in range(2):
        assert b.sync()["exit"] == 3 and len(b.sent("CommentCreate")) == 1
    assert "Issue" not in b.fake.http[n:]
    b.monkeypatch.setattr(b.fake, "_CommentCreate", real)
    b.edit("--title", "alpha card three")
    assert b.sync()["exit"] == 3 and len(b.sent("CommentCreate")) == 2
    (said,) = b.said()
    assert "alpha card three" in said


def test_a_hold_comment_a_server_error_stopped_is_tried_again(b):
    b.edit("--title", AGENT)
    b.fake.person_edit(b.iid, title=HUMAN)
    real = b.fake._CommentCreate

    def broken(v):
        b.monkeypatch.setattr(b.fake, "_CommentCreate", real)
        return {"commentCreate": None}, _error("Internal server error", "INTERNAL_SERVER_ERROR", "commentCreate")
    b.monkeypatch.setattr(b.fake, "_CommentCreate", broken)
    assert b.sync()["exit"] == 3 and b.said() == []
    assert b.sync()["exit"] == 3 and len(b.said()) == 1


def test_a_refusal_says_nothing_of_the_next_cards_hold_comment(b):
    """Linear refuses the first hold's comment and then does not answer: the second one is still to be said."""
    other = _id(b.run("create", "alpha card two", "--assignee", "lane-a", "--not-a-duplicate", "test", "--json"))
    assert b.sync()["exit"] == 0
    with contextlib.closing(kb.connect()) as conn:
        iids = {card: _rid(conn, "card", card) for card in (b.card, other)}
    for card, iid in iids.items():
        assert b.run("edit", card, "--title", "alpha step")["exit"] == 0
        b.fake.person_edit(iid, title=HUMAN)
    create, issue = b.fake._CommentCreate, b.fake._Issue

    def lost(v):
        raise OSError("synthetic outage")

    def refused(v):
        b.monkeypatch.setattr(b.fake, "_Issue", lost)
        return {"commentCreate": None}, _error("synthetic refusal", "FORBIDDEN", "commentCreate")
    b.monkeypatch.setattr(b.fake, "_CommentCreate", refused)
    assert b.sync()["exit"] == 3 and len(b.held) == 2 and b.said() == []
    b.monkeypatch.setattr(b.fake, "_CommentCreate", create)
    b.monkeypatch.setattr(b.fake, "_Issue", issue)
    assert b.sync()["exit"] == 3 and len(b.said()) == 1


def test_hold_comments_leave_the_reserve_of_the_quota(tmp_path, monkeypatch, all_assignees_spawnable):
    clock = Clock.install(monkeypatch)
    b = Board(tmp_path, monkeypatch)
    cards = [b.card, *(_id(b.run("create", f"alpha card {n}", "--assignee", "lane-a", "--not-a-duplicate", "test", "--json"))
                       for n in ("two", "three", "four", "five"))]
    assert b.sync()["exit"] == 0
    for card in cards:
        with contextlib.closing(kb.connect()) as conn:
            iid = _rid(conn, "card", card)
        assert b.run("edit", card, "--title", "alpha step")["exit"] == 0
        b.fake.person_edit(iid, title=HUMAN)
    b.fake.drain(517)                                              # a tenth of the hour's 5,000 is not linear-sync's
    step = b.sync()
    assert step["exit"] == 3 and len(b.held) == 5 and 0 < len(b.said()) < 5, step
    assert b.fake.left() >= 500
    clock.sleep(60)
    assert b.sync()["exit"] == 3 and len(b.said()) == 5


def test_a_claim_sends_no_hold_comment(b, monkeypatch):
    """A claim's flush has no share of the quota to leave (reserve 0): the hold comments wait for linear-sync."""
    import types

    from hermes_cli import kanban_linear_person as person_mod
    said = []
    monkeypatch.setattr(person_mod, "_say_holds", lambda conn, transport: said.append(transport.reserve))
    with contextlib.closing(kb.connect()) as conn:
        person_mod.announce(conn, types.SimpleNamespace(person_edits=True, reserve=0.0, _collect=None))
        assert said == []
        person_mod.announce(conn, types.SimpleNamespace(person_edits=True, reserve=0.1))
    assert said == [0.1]


def test_a_claim_costs_the_same_with_hold_comments_unsaid(b):
    """Of another card, the real claim beside two held cards whose comments never went out."""
    ids = [_id(b.run("create", f"alpha card {n}", "--assignee", "lane-a", "--not-a-duplicate", "test", "--json"))
           for n in ("two", "three", "four", "five")]
    assert b.sync()["exit"] == 0

    def claim(card):
        assert b.run("edit", card, "--title", "alpha step")["exit"] == 0
        n = len(b.fake.http)
        assert b.run("claim", card)["exit"] == 0
        return b.fake.http[n:]
    spent = claim(ids[0])
    for card in ids[1:3]:
        with contextlib.closing(kb.connect()) as conn:
            iid = _rid(conn, "card", card)
        assert b.run("edit", card, "--title", "alpha note")["exit"] == 0
        b.fake.person_edit(iid, title=HUMAN)
    b.fake.lose |= {"Issue", "CommentCreate"}
    real = b.fake._CommentCreate

    def down(v):
        raise OSError("synthetic outage")
    b.monkeypatch.setattr(b.fake, "_CommentCreate", down)
    assert b.sync()["exit"] == 3 and len(b.held) == 2 and b.said() == []
    b.monkeypatch.setattr(b.fake, "_CommentCreate", real)
    b.fake.lose.clear()
    assert claim(ids[3]) == spent and b.said() == []
    assert b.sync()["exit"] == 3 and len(b.said()) == 2


def test_a_dry_run_counts_the_hold_comments_the_real_sync_sends(b):
    b.edit("--title", AGENT)
    b.fake.person_edit(b.iid, title=HUMAN)
    step = b.run("linear-sync", "--dry-run")
    assert step["exit"] == 3 and "(mutating requests=1)" in step["stdout"] and b.said() == [], step
    assert b.sync()["exit"] == 3 and len(b.said()) == len(b.sent("CommentCreate")) == 1
    step = b.run("linear-sync", "--dry-run")                        # said by now
    assert step["exit"] == 3 and "(mutating requests=0)" in step["stdout"], step


# --- 4. comments ------------------------------------------------------------------------------------------------------

CID = "0a0a0a0a-1111-4222-8333-444444444444"


def test_a_persons_edited_and_deleted_comment_reaches_the_board(b):
    b.fake.person_comment(b.iid, CID, "use plan A")
    assert b.sync()["exit"] == 0
    who, first = f"linear:{PERSON}", [(f"linear:{PERSON}", "use plan A")]
    assert b.notes() == first
    b.fake.person_comment_edit(CID, "use plan B")
    assert b.sync()["exit"] == 0 and b.sync()["exit"] == 0
    assert b.notes() == [*first, (who, "Edited in Linear: use plan B")]
    for text in ("use plan A", "use plan B"):                      # back and forth: each is told
        b.fake.person_comment_edit(CID, text)
        b.fake.person_edit(b.iid, title=HUMAN)
        assert b.sync()["exit"] == 0
    assert [t for _, t in b.notes()][2:] == ["Edited in Linear: use plan A", "Edited in Linear: use plan B"]
    n = b.rows("SELECT MIN(local_id) FROM linear_in_comments")[0][0]
    b.fake.person_comment_delete(CID)
    assert b.sync()["exit"] == 0
    b.fake.person_edit(b.iid, title="bravo card two")
    assert b.sync()["exit"] == 0
    assert b.notes()[4:] == [(who, f"Withdrawn in Linear: comment {n}")]
    assert not [v for v in b.sent("CommentCreate")] and b.state == lo.CONFIRMED   # the notes stay on the board


def _our_comment(b):
    assert b.run("comment", b.card, "alpha comment")["exit"] == 0 and b.sync()["exit"] == 0
    return next(c["id"] for c in b.fake.comments.values() if c["body"] == "alpha comment")


def test_our_comment_edited_by_a_person_is_put_back(b):
    cid = _our_comment(b)
    b.fake.person_comment_edit(cid, "their plan")
    step = b.sync()
    assert step["exit"] == 0 and b.fake.comments[cid]["body"] == "alpha comment" and b.state == lo.CONFIRMED, step
    assert b.sent("CommentUpdate") == [{"id": cid, "input": {"body": "alpha comment"}}]
    (event, _), = b.events("linear_comment_put_back")
    assert event["found"] == "their plan"
    assert b.sync()["exit"] == 0 and len(b.sent("CommentUpdate")) == 1 and b.notes() == []


@pytest.mark.parametrize("code", ["FORBIDDEN", "INVALID_INPUT"])
def test_a_put_back_linear_refuses_does_not_hold_the_card(b, code):
    """The person's text stays in Linear and in an event, the card stays claimable, and the same text is not tried again."""
    cid = _our_comment(b)
    b.fake.person_comment_edit(cid, "their plan")
    b.monkeypatch.setattr(b.fake, "_CommentUpdate", lambda v: (
        {"commentUpdate": None}, {"message": "synthetic refusal", "extensions": {"code": code}}))
    for _ in range(3):
        b.sync()
        assert b.state == lo.CONFIRMED and b.fake.comments[cid]["body"] == "their plan"
    assert len(b.sent("CommentUpdate")) == 1
    assert [e["found"] for e, _ in b.events(person.REFUSED)] == ["their plan"]
    step = b.run("claim", b.card)
    assert step["exit"] == 0, step


@pytest.mark.parametrize("why", ["Rate limit exceeded", {
    "message": "Internal server error", "extensions": {"code": "INTERNAL_SERVER_ERROR"}}], ids=["rate", "server"])
def test_a_put_back_that_was_not_refused_is_tried_again(b, why):
    cid = _our_comment(b)
    b.fake.person_comment_edit(cid, "their plan")
    b.fake.fail_alias["CommentUpdate"] = why
    assert b.sync()["exit"] == 3 and b.fake.comments[cid]["body"] == "their plan" and b.events(person.REFUSED) == []
    assert b.sync()["exit"] == 0 and b.fake.comments[cid]["body"] == "alpha comment"


def test_a_put_back_linear_answers_with_success_false_is_tried_again(b):
    cid = _our_comment(b)
    b.fake.person_comment_edit(cid, "their plan")
    real = b.fake._CommentUpdate
    b.monkeypatch.setattr(b.fake, "_CommentUpdate", lambda v: ({"commentUpdate": {"success": False}}, None))
    assert b.sync()["exit"] == 3 and b.fake.comments[cid]["body"] == "their plan" and b.events(person.REFUSED) == []
    b.monkeypatch.setattr(b.fake, "_CommentUpdate", real)
    assert b.sync()["exit"] == 0 and b.fake.comments[cid]["body"] == "alpha comment"


def test_a_put_back_works_after_author_labels_were_switched_on(b):
    """The comment's index entry has no author label, and nobody ran ``--attribution-upgrade``."""
    cfg = kb.kanban_home() / "config.yaml"
    cfg.write_text(cfg.read_text().replace(ATTR, ""))
    assert b.run("comment", b.card, "alpha step")["exit"] == 0 and b.sync()["exit"] == 0
    cid = next(c["id"] for c in b.fake.comments.values() if c["body"] == "alpha step")
    cfg.write_text(cfg.read_text() + ATTR)
    b.fake.person_comment_edit(cid, "their plan")
    step = b.sync()
    assert step["exit"] == 0 and b.fake.comments[cid]["body"] == "alpha step" and b.state == lo.CONFIRMED, step
    assert [e["found"] for e, _ in b.events("linear_comment_put_back")] == ["their plan"]
    assert b.run("claim", b.card)["exit"] == 0


def test_a_put_back_on_an_issue_that_left_the_team_stops_no_other_card(b):
    cid = _our_comment(b)
    other = _id(b.run("create", "alpha card two", "--assignee", "lane-a", "--not-a-duplicate", "test", "--json"))
    assert b.sync()["exit"] == 0
    with contextlib.closing(kb.connect()) as conn:
        iid = _rid(conn, "card", other)
    b.fake.person_comment_edit(cid, "their plan")
    b.fake.fail_alias["CommentUpdate"] = "Rate limit exceeded"
    assert b.sync()["exit"] == 3
    b.fake.person_comment_delete(cid)
    b.fake.person_edit(b.iid, team=OTHER_TEAM)
    assert b.run("edit", other, "--title", "alpha card three")["exit"] == 0
    step = b.sync()
    assert step["exit"] == 3 and b.fake.issues[iid]["title"] == "alpha card three", step


def test_many_put_backs_cost_as_many_requests_as_one(b):
    texts = [f"alpha comment {n}" for n in ("two", "three", "four", "five", "six", "seven", "eight")]
    for text in texts:
        assert b.run("comment", b.card, text)["exit"] == 0
    assert b.sync()["exit"] == 0
    ids = [c["id"] for c in b.fake.comments.values() if c["body"] in texts]
    spent = []
    for some in (ids[:1], ids):
        for cid in some:
            b.fake.person_comment_edit(cid, "their plan")
        n = len(b.fake.http)
        assert b.sync()["exit"] == 0 and {b.fake.comments[c]["body"] for c in ids} == set(texts)
        spent.append(b.fake.http[n:])
    assert spent[0] == spent[1] and len(b.events("linear_comment_put_back")) == 8


def test_put_backs_in_two_batches_are_each_read_again(b):
    assert b.run("comment", b.card, "alpha step")["exit"] == 0
    ids = [_our_comment(b), next(c["id"] for c in b.fake.comments.values() if c["body"] == "alpha step")]
    b.monkeypatch.setattr(lt, "BATCH", 1)
    b.monkeypatch.setattr(lt, "SPLIT_BATCH", 1)
    for cid in ids:
        b.fake.person_comment_edit(cid, "their plan")
    assert b.sync()["exit"] == 0 and [b.fake.comments[c]["body"] for c in ids] == ["alpha comment", "alpha step"]


def test_a_put_back_overwrites_and_keeps_the_text_of_that_moment(b):
    """The person writes again after the batch read the comment, just before it is written over."""
    cid = _our_comment(b)
    b.fake.person_comment_edit(cid, "their plan A")
    read = b.fake._ReadBatch

    def then_person(v):
        reply = read(v)
        if cid in v["comments"]:
            b.monkeypatch.setattr(b.fake, "_ReadBatch", read)
            b.fake.person_comment_edit(cid, "their plan B")
        return reply
    b.monkeypatch.setattr(b.fake, "_ReadBatch", then_person)
    assert b.sync()["exit"] == 0 and b.fake.comments[cid]["body"] == "alpha comment"
    assert [e["found"] for e, _ in b.events("linear_comment_put_back")] == ["their plan B"]


def test_a_comment_the_person_restored_meanwhile_is_not_written(b):
    cid = _our_comment(b)
    b.fake.person_comment_edit(cid, "their plan")
    read = b.fake._ReadBatch

    def then_person(v):
        reply = read(v)
        if cid in v["comments"]:
            b.monkeypatch.setattr(b.fake, "_ReadBatch", read)
            b.fake.person_comment_edit(cid, "alpha comment")
        return reply
    b.monkeypatch.setattr(b.fake, "_ReadBatch", then_person)
    assert b.sync()["exit"] == 0 and b.state == lo.CONFIRMED
    assert b.sent("CommentUpdate") == [] and b.events("linear_comment_put_back") == []


def test_a_comment_deleted_before_it_was_put_back_does_not_hold_the_card(b):
    cid = _our_comment(b)
    b.fake.person_comment_edit(cid, "their plan")
    read = b.fake._ReadBatch

    def then_gone(v):
        b.monkeypatch.setattr(b.fake, "_ReadBatch", read)
        b.fake.person_comment_delete(cid)
        return read(v)
    b.monkeypatch.setattr(b.fake, "_ReadBatch", then_gone)
    step = b.sync()
    assert step["exit"] == 0 and b.state == lo.CONFIRMED and cid not in b.fake.comments, step
    assert b.run("claim", b.card)["exit"] == 0


def _trash(b, iid):
    issue = b.fake.issues[iid]
    b.fake._touch(iid, PERSON)
    issue["archivedAt"], issue["trashed"] = issue["updatedAt"], True


def _restore(b, iid):
    b.fake.issues[iid]["archivedAt"] = b.fake.issues[iid]["trashed"] = None
    b.fake._touch(iid, PERSON)


def _put_back_fails(b, cid):
    b.fake.person_comment_edit(cid, "their plan")
    b.fake.fail_alias["CommentUpdate"] = "Rate limit exceeded"
    assert b.sync()["exit"] == 3 and b.state == lo.PENDING and b.fake.comments[cid]["body"] == "their plan"


@pytest.mark.parametrize("how", [_trash, lambda b, iid: b.fake.purge(iid)], ids=["trash", "purge"])
def test_a_put_back_whose_issue_is_gone_does_not_hold_the_card(b, how):
    """As without the key: nothing of the card is unsent, and a claim asks Linear and says what is wrong there."""
    cid = _our_comment(b)
    _put_back_fails(b, cid)
    how(b, b.iid)
    n = len(b.sent("CommentUpdate"))
    for _ in range(2):
        step = b.sync()
        assert step["exit"] == 0 and b.held == [] and b.state == lo.CONFIRMED, step
    step = b.run("claim", b.card)
    assert "linear_native_unknown" in step["stderr"] and len(b.sent("CommentUpdate")) == n, step
    assert b.iid not in b.fake.issues or b.fake.issues[b.iid]["trashed"]


def test_a_put_back_goes_on_when_its_issue_is_back_from_the_trash(b):
    cid = _our_comment(b)
    _put_back_fails(b, cid)
    _trash(b, b.iid)
    assert b.sync()["exit"] == 0
    _restore(b, b.iid)
    assert b.sync()["exit"] == 0 and b.fake.comments[cid]["body"] == "alpha comment" and b.state == lo.CONFIRMED
    assert b.run("claim", b.card)["exit"] == 0


def test_a_comment_changed_on_the_board_is_not_taken_for_a_put_back(b):
    """The board's own text changed after the put-back failed: that is unsent, whatever became of the issue."""
    cid = _our_comment(b)
    _put_back_fails(b, cid)
    with contextlib.closing(kb.connect()) as conn, kb.write_txn(conn):
        conn.execute("UPDATE task_comments SET body = 'alpha comment two' WHERE body = 'alpha comment'")
    b.fake.purge(b.iid)
    step = b.sync()
    assert step["exit"] == 3 and b.state == lo.PENDING, step
    assert "comment_issue_gone" in step["stdout"] and "restore the original" not in step["stdout"], step
    assert b.run("linear-unenrol", "--name", b.card)["exit"] == 0 and b.sync()["exit"] == 0   # the way out it names
    assert b.iid in b.fake.issues and "alpha comment two" in [c["body"] for c in b.fake.comments.values()]


def test_every_text_a_put_back_overwrites_is_kept(b):
    cid = _our_comment(b)
    b.fake.person_comment_edit(cid, "their plan A")
    b.fake.fail_alias["CommentUpdate"] = "Rate limit exceeded"
    assert b.sync()["exit"] == 3
    assert b.fake.comments[cid]["body"] == "their plan A"
    b.fake.person_comment_edit(cid, "their plan B")
    assert b.sync()["exit"] == 0 and b.fake.comments[cid]["body"] == "alpha comment"
    assert [e["found"] for e, _ in b.events("linear_comment_put_back")] == ["their plan A", "their plan B"]
    b.fake.person_comment_edit(cid, "their plan B")                # the same words again are another edit
    assert b.sync()["exit"] == 0 and b.fake.comments[cid]["body"] == "alpha comment"
    assert len(b.events("linear_comment_put_back")) == 3


def test_a_deleted_comment_of_ours_is_left_to_its_own_check(b):
    cid = _our_comment(b)
    b.fake.person_comment_delete(cid)
    assert b.sync()["exit"] == 0 and cid not in b.fake.comments and b.notes() == []


def test_a_comment_deleted_before_it_was_put_back_is_sent_again_by_the_drift_check(b):
    cfg = kb.kanban_home() / "config.yaml"
    cfg.write_text(cfg.read_text() + "        drift_check: true\n")
    cid = _our_comment(b)
    b.fake.person_comment_edit(cid, "their plan")
    b.fake.fail_alias["CommentUpdate"] = "Rate limit exceeded"
    assert b.sync()["exit"] == 3
    b.fake.person_comment_delete(cid)
    assert [b.sync()["exit"] for _ in range(3)][-1] == 0            # the run that finds it says so, and exits 3
    assert b.fake.comments[cid]["body"] == "alpha comment" and b.state == lo.CONFIRMED


# --- the board's checkpoint and rebuild ---------------------------------------------------------------------------------

def test_a_split_board_is_certified_and_rebuilt_after_all_of_it(tmp_path, monkeypatch, all_assignees_spawnable):
    b = Board(tmp_path, monkeypatch, split=True)
    cid = _our_comment(b)
    b.fake.person_comment(b.iid, CID, "use plan A")
    b.edit("--body", "alpha step", "--priority", "40")
    b.fake.person_edit(b.iid, title=HUMAN, priority=1)
    assert b.sync()["exit"] == 0
    b.fake.person_comment_edit(CID, "use plan B")
    b.fake.person_comment_edit(cid, "their plan")
    step = b.sync()
    assert step["exit"] == 0 and "checkpoint: confirmed" in step["stdout"], step
    assert cp.read(cp._path(kb.kanban_db_path().resolve()))["state"] == "clean"
    rebuilt, (view,) = _cold(tmp_path, monkeypatch, b.card)[:2]
    assert rebuilt["exit"] == 0 and "matched-to-checkpoint" in rebuilt["stdout"], rebuilt
    assert HUMAN in json.dumps(view) and "alpha step" in json.dumps(view)


def test_a_dry_run_sends_and_changes_nothing(b):
    cid = _our_comment(b)
    b.edit("--title", AGENT, "--body", "alpha step")
    b.fake.person_edit(b.iid, title=HUMAN)
    b.fake.person_comment_edit(cid, "their plan")
    before, linear = b.rows("SELECT * FROM task_events"), json.dumps([b.fake.issues, b.fake.comments])
    step = b.run("linear-sync", "--dry-run")
    assert step["exit"] == 3 and json.dumps([b.fake.issues, b.fake.comments]) == linear, step
    assert b.rows("SELECT * FROM task_events") == before and b.held == [] and b.local[:2] == (AGENT, "alpha step")


def test_a_dry_run_counts_a_put_back_as_the_real_sync_does_it(b):
    cid = _our_comment(b)
    b.fake.person_comment_edit(cid, "their plan")
    step = b.run("linear-sync", "--dry-run")
    assert step["exit"] == 0 and "would send cards=0 comments=1" in step["stdout"], step
    assert "(mutating requests=1)" in step["stdout"] and b.fake.comments[cid]["body"] == "their plan"
    assert b.sync()["exit"] == 0 and len(b.sent("CommentUpdate")) == 1


# --- the key ----------------------------------------------------------------------------------------------------------

def _story(b):
    """Every case above on one board; what each sync answered."""
    out = []
    cid = _our_comment(b)
    b.fake.person_comment(b.iid, CID, "use plan A")
    out.append(b.sync()["exit"])
    b.fake.person_comment_edit(CID, "use plan B")
    b.fake.person_comment_edit(cid, "their plan")
    out.append(b.sync()["exit"])
    b.edit("--body", "alpha step", "--priority", "40")
    b.fake.person_edit(b.iid, title=HUMAN, priority=1)
    out += [b.sync()["exit"], b.sync()["exit"]]
    return out


def test_without_the_key_nothing_changes(tmp_path, monkeypatch, all_assignees_spawnable):
    b = Board(tmp_path, monkeypatch, on=False)

    def never(*a, **kw):
        raise AssertionError("person_edits code ran on a board without the key")
    for name in ("merge", "release", "_say_holds", "note_changes", "put_back", "edited_during_send"):
        monkeypatch.setattr(person, name, never)
    monkeypatch.setattr(lt.LinearTransport, "_comment_changes", never)
    assert _story(b) == [0, 0, 3, 3]
    assert b.held == ["person_edit title priority local=40 linear=1"] and b.said() == []
    assert b.local == (OLD, "alpha step", 40) and b.issue == (HUMAN, "alpha note", 1)
    assert [t for _, t in b.notes()] == ["use plan A"] and b.sent("CommentUpdate") == []


def test_without_the_key_a_permission_error_is_still_an_auth_failure(tmp_path, monkeypatch, all_assignees_spawnable):
    b = Board(tmp_path, monkeypatch, on=False)
    b.fake.fail_alias["CommentCreate"] = {"message": "synthetic refusal", "extensions": {"code": "FORBIDDEN"}}
    assert b.run("comment", b.card, "alpha comment")["exit"] == 0
    step = b.sync()
    assert step["exit"] == 3 and "send_uncertain: LinearError" in step["stdout"], step


def test_the_key_must_be_a_boolean(tmp_path, monkeypatch, all_assignees_spawnable):
    b = Board(tmp_path, monkeypatch, on=False)
    cfg = kb.kanban_home() / "config.yaml"
    cfg.write_text(cfg.read_text() + "        person_edits: yes please\n")
    step = b.sync()
    assert step["exit"] == 2 and "person_edits must be a boolean" in step["stderr"], step


def test_an_idle_sync_still_costs_two_requests(b):
    b.sync()
    n = len(b.fake.http)
    assert b.sync()["exit"] == 0 and b.fake.http[n:] == ["Viewer", "Issues"]
