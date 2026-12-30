"""t_9ff7880c, t_f96b8f73: ``person_edits`` is refused beside masked texts, an enrollment profile and the intake of people's
issues, and what it does on the boards that are left when a send does not show, when two texts are held for two reasons, and when a rule of the board refuses a text.
Real verbs against the recorded GraphQL fake; made-up text, no network."""
from __future__ import annotations

import contextlib
import sys

import pytest

from hermes_cli import kanban_backend_setting as settings, kanban_close_on_main as close_on_main, kanban_db as kb
from hermes_cli import kanban_linear_out as lo, kanban_linear_person as person, kanban_ruling_citation as citation
from tests.hermes_cli.linear_fake import PERSON, FakeLinear
from tests.hermes_cli.test_kanban_linear_native_intake import NATIVE, _board as _native_board, _candidate, _native
from tests.hermes_cli import test_kanban_linear_split_index as split_index
from tests.hermes_cli.test_kanban_linear_person_edits import AGENT, HUMAN, KEY, OLD, Board, _masks, lift
from tests.hermes_cli.test_kanban_linear_w5 import _inject, cli

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="fcntl board sync lock")
REAL_TEXT = '        real_text: {approved_ref: "12345678901234567"}\n'
refuses = settings.person_edits                                    # ``Board(split=True)`` lifts it


@pytest.fixture
def b(tmp_path, monkeypatch, all_assignees_spawnable):
    return Board(tmp_path, monkeypatch)


def _native_card(tmp_path, monkeypatch, on=True, first=None):
    """A confirmed card of an issue a person created. ``first`` breaks its first send, which only binds it, returns what
    ends that, and leaves the card at that."""
    if on:
        lift(monkeypatch)
    fake = FakeLinear()
    _inject(monkeypatch, fake)
    _native_board(tmp_path, monkeypatch, creators=[PERSON])
    monkeypatch.setattr("agent.redact.known_secret_classes", lambda text: ())
    cfg = kb.kanban_home() / "config.yaml"
    cfg.write_text(cfg.read_text() + REAL_TEXT + "        send: deferred\n" + (KEY if on else ""))
    _native(fake, title=OLD, description="alpha note")
    b = Board.__new__(Board)
    b.fake, b.iid, b.start, b.real, b.monkeypatch = fake, NATIVE, 0, False, monkeypatch
    up = first(b) if first else None
    assert b.sync()["exit"] == (3 if first else 0)
    with contextlib.closing(kb.connect()) as conn:
        b.card = card = _candidate(conn)
    if up:
        up()
        assert b.state == lo.PENDING
        return b
    b.run("assign", card, "lane-a")
    b.run("triage-resolve", card, "--to", "todo", "--reason", "alpha bravo")
    assert b.sync()["exit"] == 0 and b.state == lo.CONFIRMED
    return b


def _rule(monkeypatch, refused, body_rule=False):
    """A rule of the board that refuses the text ``refused``."""
    def check(conn, fields, **_):
        if any(refused in (text or "") for _, text in fields):
            raise ValueError("synthetic rule")

    def check_body(body, verb="create"):
        check(None, [("body", body)])
    if body_rule:
        monkeypatch.setattr(close_on_main, "check_body", check_body)
    else:
        monkeypatch.setattr(citation, "validate_fields", check)


# --- the key is refused beside others -----------------------------------------------------------------------------------

@pytest.mark.parametrize("argv", [("linear-sync",), ("linear-sync", "--dry-run")], ids=["sync", "dry_run"])
@pytest.mark.parametrize("key,value", [("masked_texts", "true"), ("enrollment_profile", "split"),
                                       ("enrollment_profile", "large"), ("enrollment_profile", "compact"),
                                       ("intake_creators", "[]"), ("intake_scope", "dedicated-team")])
def test_person_edits_is_refused_beside(tmp_path, monkeypatch, all_assignees_spawnable, key, value, argv):
    monkeypatch.setattr(split_index, "SPLIT", f"        enrollment_profile: {value}\n")   # what the board is enrolled with
    b = Board(tmp_path, monkeypatch, split=key == "enrollment_profile", on=False)
    monkeypatch.setattr(settings, "person_edits", refuses)
    if key == "masked_texts":
        _masks(b)
        assert b.sync()["exit"] == 0
    elif key.startswith("intake"):
        cfg = kb.kanban_home() / "config.yaml"
        cfg.write_text(cfg.read_text() + f"        {key}: {value}\n")
    b.edit("--title", AGENT)
    b.fake.person_edit(b.iid, title=HUMAN)
    b.switch(True)
    asked = len(b.fake.http)
    step = b.run(*argv)
    assert step["exit"] == 2 and step["stdout"] == "" and step["stderr"].count("person_edits_not_with:") == 1, step
    assert f"person_edits_not_with:{key}: a board with {key}: {value} " in step["stderr"] and "remove person_edits from its entry" in step["stderr"]
    assert b.run("claim", b.card)["exit"] != 0 and len(b.fake.http) == asked     # nothing is read, nothing is sent
    assert (b.local[0], b.issue[0]) == (AGENT, HUMAN)
    b.switch(False)
    assert b.sync()["exit"] == 3 and b.held == ["person_edit title"]


@pytest.mark.parametrize("more", [{}, {"masked_texts": False}, {"withheld_texts": True, "drift_check": True}])
def test_person_edits_is_on_beside_anything_else(more):
    assert settings.person_edits({"person_edits": True, **more})
    assert not settings.person_edits({"person_edits": False, "masked_texts": True, "enrollment_profile": "split"})


def test_a_board_with_a_card_of_a_persons_issue_is_refused_until_the_key_is_gone(tmp_path, monkeypatch, all_assignees_spawnable):
    """t_f96b8f73. Its intake is off again, so its settings alone do not say it."""
    b = _native_card(tmp_path, monkeypatch, on=False)
    cfg = kb.kanban_home() / "config.yaml"
    cfg.write_text("".join(line for line in cfg.read_text().splitlines(True) if "intake_" not in line))
    b.edit("--title", AGENT, "--priority", "10")
    b.fake.person_edit(b.iid, description="bravo step", priority=1)
    b.switch(True)
    was, asked = (b.local, b.issue, b.held), len(b.fake.http)
    for argv in (("linear-sync",), ("linear-sync", "--dry-run"), ("linear-unenrol", "--name", b.card)):
        step = b.run(*argv)
        assert step["exit"] == 2 and f"refused: {person.NATIVE}:{b.card}: " in step["stderr"], step
    step = b.run("claim", b.card)
    assert step["exit"] == 1 and f"linear_{person.NATIVE}" in step["stderr"] and b.card in step["stderr"], step
    assert f"linear_{person.NATIVE}" in b.run("show", b.card)["stdout"]
    assert (b.local, b.issue, b.held) == was and len(b.fake.http) == asked   # nothing read, sent or imported
    b.switch(False)
    assert b.sync()["exit"] == 3 and b.held == ["person_edit body priority local=10 linear=1"]


# --- a send that does not show ------------------------------------------------------------------------------------------

def _drop(b, *names):
    """Linear answers these mutations with success and keeps what it had. Returns what applies them after all."""
    late, real = [], {name: getattr(b.fake, name) for name in names}
    replies = {"_IssueUpdate": lambda v: {"issueUpdate": {"success": True, "issue": b.fake._stored(v["id"])}},
               "_AttachmentCreate": lambda v: {"attachmentCreate": {"success": True}}}

    def dropped(name):
        def answer(v):
            late.append((name, v))
            return replies[name](v), None
        return answer
    for name in names:
        b.monkeypatch.setattr(b.fake, name, dropped(name))

    def apply():
        for name in names:
            b.monkeypatch.setattr(b.fake, name, real[name])
        for name, v in late:
            real[name](v)
    return apply


def _block(b):
    with contextlib.closing(kb.connect()) as conn:
        assert kb.block_task(conn, b.card, reason="synthetic", kind="needs_input")


def _writes(b):
    return b.fake.http.count("WriteBatch")


@pytest.mark.parametrize("during", [{}, {"title": HUMAN}, {"description": "bravo step"}], ids=["nobody", "title", "body"])
@pytest.mark.parametrize("edit", ["title", "body", "priority", "status"])
@pytest.mark.parametrize("board,lost", [("plain", ("_IssueUpdate", "_AttachmentCreate")), ("plain", ("_AttachmentCreate",)),
                                        ("native", ("_AttachmentCreate",))], ids=["issue_and_record", "record", "native_record"])
def test_a_send_that_does_not_show_is_held_once_and_never_sent_again_by_itself(
        tmp_path, monkeypatch, all_assignees_spawnable, board, lost, edit, during):
    """The independent reader's P1: with nothing for ``judge`` to hold, each sync sent it again, and nobody was told."""
    b = _native_card(tmp_path, monkeypatch) if board == "native" else Board(tmp_path, monkeypatch)
    _drop(b, *lost)
    if edit == "status":
        _block(b)
    else:
        b.edit(f"--{edit}", {"title": AGENT, "body": "alpha step", "priority": "10"}[edit])
    write = b.fake._write_batch

    def then_person(query, v):
        monkeypatch.setattr(b.fake, "_write_batch", write)
        reply = write(query, v)
        b.fake.person_edit(b.iid, **during)
        return reply
    if during:
        monkeypatch.setattr(b.fake, "_write_batch", then_person)
    for _ in range(3):
        b.sync()
    sent, seen = _writes(b), (b.held, b.state, b.said(), b.local, b.issue)
    assert (b.state == lo.CONFIRMED and not b.held) or (len(b.held) == len(b.said()) == 1), seen
    if edit == "status" or board == "native" and not during:
        assert b.held == ["readback_mismatch"]
    for _ in range(20):
        b.sync()
    assert _writes(b) == sent and (b.held, b.state, b.said(), b.local, b.issue) == seen


@pytest.mark.parametrize("then", ["shows", "agent_edits", "person_edits", "release"])
def test_a_hold_for_a_send_that_did_not_show_ends(b, then):
    """When it shows after all, when the card is another one by now, or by a release."""
    apply = _drop(b, "_IssueUpdate", "_AttachmentCreate")
    _block(b)
    assert b.sync()["exit"] == 3 and b.held == ["readback_mismatch"] and "does not show" in b.said()[0]
    assert "linear_conflict" in b.run("claim", b.card)["stderr"]
    apply()
    if then == "shows":
        sent = _writes(b)
        assert b.sync()["exit"] == 0 and _writes(b) == sent
    elif then == "agent_edits":
        b.edit("--title", AGENT)
    elif then == "person_edits":
        b.fake.person_edit(b.iid, title=HUMAN)
    else:
        assert b.run("linear-release", b.card, "--stands", "agent")["exit"] == 0
    assert b.sync()["exit"] == 0 and b.held == [] and b.state == lo.CONFIRMED and len(b.said()) == 1
    assert b.local[0] == b.issue[0] == {"agent_edits": AGENT, "person_edits": HUMAN}.get(then, OLD)
    assert b.fake.issues[b.iid]["state"] == "state-blocked"


def test_an_agents_title_after_a_send_that_did_not_show_is_no_collision(b):
    _drop(b, "_AttachmentCreate")
    b.edit("--title", AGENT)
    _block(b)
    assert b.sync()["exit"] == 3 and b.held == ["readback_mismatch"] and b.issue[0] == AGENT
    b.edit("--title", "alpha card three")
    assert b.sync()["exit"] == 3 and b.held == ["readback_mismatch"] and b.issue[0] == "alpha card three"


# --- two texts held for two reasons -------------------------------------------------------------------------------------

@pytest.mark.parametrize("stands,title", [("person", HUMAN), ("agent", AGENT)])
def test_a_corrected_text_beside_a_collision_is_taken_at_the_next_sync(b, stands, title):
    """Prism 43ac02460846."""
    b.edit("--title", AGENT)
    b.fake.person_edit(b.iid, title=HUMAN, description="origin: bravo")
    assert b.sync()["exit"] == 3 and b.held == ["person_edit title"] and b.local[1] == "alpha note"
    b.fake.person_edit(b.iid, description="bravo step")
    assert b.sync()["exit"] == 3 and b.held == ["person_edit title"] and b.local[:2] == (AGENT, "bravo step")
    assert b.run("linear-release", b.card, "--stands", stands)["exit"] == 0 and b.sync()["exit"] == 0
    assert b.local[:2] == b.issue[:2] == (title, "bravo step") and b.held == [] and len(b.said()) == 1


def test_the_text_only_the_person_can_correct_is_held_once_the_collision_is_released(b):
    b.edit("--title", AGENT)
    b.fake.person_edit(b.iid, title=HUMAN, description="origin: bravo")
    assert b.sync()["exit"] == 3
    assert b.run("linear-release", b.card, "--stands", "agent")["exit"] == 0
    for _ in range(2):
        assert b.sync()["exit"] == 3 and b.held == ["person_edit body untaken"] and len(b.said()) == 2
    assert b.local[:2] == (AGENT, "alpha note") and b.issue[1] == "origin: bravo"


# --- a rule of the board refuses a text ---------------------------------------------------------------------------------

def test_a_priority_a_rule_refuses_as_well_stops_no_sync(b):
    """Whatever the write of the priority alone runs into, the text is held, and the priority is not taken for settled."""
    def never(*args, **kwargs):
        raise ValueError("synthetic rule")
    edit = kb.edit_task
    b.fake.person_edit(b.iid, title=HUMAN, priority=4)
    b.monkeypatch.setattr(kb, "edit_task", never)
    for _ in range(2):
        assert b.sync()["exit"] == 3 and b.held == ["person_edit title untaken priority local=75 linear=4"]
        assert b.local == (OLD, "alpha note", 75)
    b.monkeypatch.setattr(kb, "edit_task", edit)
    for _ in range(2):                                             # the priority by the poll after it
        assert b.sync()["exit"] == 0 and b.held == [] and b.local[0] == HUMAN
    assert lo.priority_bucket(b.local[2]) == b.issue[2] == 4


@pytest.mark.parametrize("body_rule", [False, True], ids=["citation", "close_on_main"])
def test_a_person_release_of_a_text_a_rule_refuses_changes_nothing(b, body_rule):
    """Prism 7e4521907812."""
    _rule(b.monkeypatch, "bravo step", body_rule)
    b.fake.person_edit(b.iid, description="bravo step", priority=4)
    assert b.sync()["exit"] == 3 and b.held == ["person_edit body untaken"]
    before = [b.rows(f"SELECT * FROM {t} ORDER BY 1, 2") for t in ("tasks", "kanban_linear_out_text", "task_events",
                                                                   "kanban_linear_out_conflict", "kanban_capture_dirty")]
    sent = _writes(b)
    step = b.run("linear-release", b.card, "--stands", "person")
    assert step["exit"] == 2 and "Correct the description in Linear" in step["stderr"] and "Nothing changed" in step["stderr"], step
    assert before == [b.rows(f"SELECT * FROM {t} ORDER BY 1, 2") for t in (
        "tasks", "kanban_linear_out_text", "task_events", "kanban_linear_out_conflict", "kanban_capture_dirty")]
    assert _writes(b) == sent
    b.fake.person_edit(b.iid, description="bravo note")
    assert b.sync()["exit"] == 0 and b.held == [] and b.local[1] == b.issue[1] == "bravo note"


def test_a_person_release_is_not_refused_for_the_boards_own_text(b):
    """The rule is asked about what the release puts on the card, not about what is there."""
    b.edit("--title", AGENT, "--body", "alpha step")
    b.fake.person_edit(b.iid, title=HUMAN)
    assert b.sync()["exit"] == 3
    _rule(b.monkeypatch, "alpha step")
    assert b.run("linear-release", b.card, "--stands", "person")["exit"] == 0
    assert b.local[:2] == b.issue[:2] == (HUMAN, "alpha step") and b.state == lo.CONFIRMED


# --- a release settles what its hold names ------------------------------------------------------------------------------

def test_a_person_release_of_the_title_leaves_a_priority_only_the_agent_changed(b):
    b.edit("--title", AGENT)
    b.fake.person_edit(b.iid, title=HUMAN)
    assert b.sync()["exit"] == 3 and b.held == ["person_edit title"]
    b.edit("--priority", "95")
    flush, after = lo.flush_cards, []

    def look(*args, **kwargs):
        after.append(b.local[2])
        return flush(*args, **kwargs)
    b.monkeypatch.setattr(lo, "flush_cards", look)
    assert b.run("linear-release", b.card, "--stands", "person")["exit"] == 0 and after == [95]
    assert b.sync()["exit"] == 0 and b.held == [] and b.local[0] == b.issue[0] == HUMAN and b.state == lo.CONFIRMED
    assert (b.local[2], b.issue[2]) == (95, 1)


@pytest.mark.parametrize("title", [None, HUMAN], ids=["body_only", "and_a_title"])
def test_a_refused_text_held_before_the_key_was_on_is_judged_anew_before_its_release(tmp_path, monkeypatch,
                                                                                       all_assignees_spawnable, title):
    b = _native_card(tmp_path, monkeypatch)                     # on once before, so the board has its proof (t_003374ba)
    b.switch(False)
    was = b.local
    b.fake.person_edit(b.iid, description="x" * 50001)
    assert b.sync()["exit"] == 3 and b.held == ["native_text_rejected"]
    b.switch(True)
    if title:
        b.fake.person_edit(b.iid, title=title)
    step = b.run("linear-release", b.card, "--stands", "agent")   # that hold names no text to settle
    assert step["exit"] == 2 and "run linear-sync first" in step["stderr"] and b.held == ["native_text_rejected"], step
    assert b.sync()["exit"] == 3 and b.held == ["person_edit body untaken"] and len(b.said()) == 1
    assert b.run("linear-release", b.card, "--stands", "agent")["exit"] == 0
    for _ in range(3):
        assert b.sync()["exit"] == 0 and b.held == [] and len(b.said()) == 1
        assert b.local[:2] == (title or was[0], was[1]) and b.issue[:2] == (title or OLD, "alpha note")
