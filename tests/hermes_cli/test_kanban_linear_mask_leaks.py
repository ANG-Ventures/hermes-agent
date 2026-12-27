"""``masked_texts: true``: the nine cases in which a part of a hidden value left, a person's edit went unseen or a comment
could not be confirmed any more (t_c4661322, found on hermes-agent#1674). Each test names the finding it reproduces.
Real ``linear-sync`` and ``linear-release`` against the recorded GraphQL fake. Every value here is made up.
"""
from __future__ import annotations

import contextlib
import json
import math
import sys

import pytest

from hermes_cli import kanban_db as kb, kanban_linear_mask as km, kanban_linear_out as lo
from hermes_cli import kanban_linear_secret_release as sr
from tests.hermes_cli import test_kanban_linear_masked_texts as masked_tests
from tests.hermes_cli.test_kanban_linear_checkpoint import matched
from tests.hermes_cli.test_kanban_linear_checkpoint_bootstrap import _iid
from tests.hermes_cli.test_kanban_linear_checkpoint_withheld_texts import SECRET, _cold, _show, _witness
from tests.hermes_cli.test_kanban_linear_masked_texts import (
    BODY, LINE, OTHER, SENT, VALUE, _body, _config, _cut, _gate, _no_secret, _priority, _sync, _texts)
from tests.hermes_cli.test_kanban_linear_native_intake import NATIVE
from tests.hermes_cli.test_kanban_linear_secret_release import MUTATING, _card, _comment, _edit, _state, _taken_in
from tests.hermes_cli.test_kanban_linear_w5 import cli

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="fcntl board sync lock")

board, unswitched, fake = masked_tests.board, masked_tests.unswitched, masked_tests.fake   # fixtures

DOTTED = f"......{VALUE}"


def _reason(card):
    with contextlib.closing(kb.connect()) as conn:
        row = conn.execute("SELECT reason FROM kanban_linear_out_conflict WHERE key = ?", (card,)).fetchone()
    return row and row[0]


def _bodies(fake):
    return sorted(c["body"] for c in fake.comments.values())


# --- a value that goes on, or cannot be told ----------------------------------------------------------------------

@pytest.mark.parametrize("text", [
    pytest.param(f"password={VALUE} \\\n{OTHER}", id="2d24fdc64b6c-space-before-backslash"),
    pytest.param(f"password={VALUE}\t\\\r\n{OTHER}", id="2d24fdc64b6c-tab-and-crlf"),
    pytest.param(f"password: {VALUE}\n\n  {OTHER}", id="725db3107cfc-blank-line"),
    pytest.param(f"password: {VALUE}\n \n\t\n  {OTHER}", id="725db3107cfc-blank-lines-with-spaces"),
    pytest.param(f"> DB_PASSWORD={VALUE}\n>\n>   {OTHER}", id="725db3107cfc-blank-line-in-a-quote"),
    pytest.param(f'{{"password": "{DOTTED}"}}\ncopy {DOTTED}', id="385f887f0ef6-leading-dots"),
    pytest.param(f'{{"password": "***{VALUE}"}}\ncopy ***{VALUE}', id="385f887f0ef6-leading-stars"),
    pytest.param(f'{{"password": "abcd..{VALUE}"}}\ncopy abcd..{VALUE}', id="385f887f0ef6-dots-beside-the-cut"),
    pytest.param(f'{{"password": "ab\\"cd{VALUE}"}}\ncopy ab"cd{VALUE}', id="385f887f0ef6-an-escape-in-the-value"),
])
def test_nothing_of_a_value_that_goes_on_or_cannot_be_told_leaves(fake, text):
    assert km.mask(text) is None
    made = km.mask(f"one\n{text}")   # None where a copy before it could not be found
    assert made is None or made[0] == _cut("one")
    _comment(_card("talk", "plain"), f"one\n{text}")
    card = _card("job", text)
    _sync(code=3)
    _no_secret(fake)
    assert [card, "body", SECRET] in [t[:3] for t in _witness()["withheld_texts"]["texts"]]
    assert [c["body"] for c in fake.comments.values()] == ([made[0]] if made else [])
    assert _gate(card) == lo.REFUSE_PENDING


@pytest.mark.parametrize("line,judged,want", [
    ("a=XY b=Z", "a=*** b=***", {"XY", "Z"}),
    ("a=X b= b=Z", "a=*** b=***", None),              # the first value is ``X`` or ``X b=``
    ('p="abcd..0123456789..WXYZ"', 'p="abcd.....WXYZ"', None),   # which dots are the redactor's
    ('p="ab\\"cd"', 'p="***"', None),                   # a copy of it elsewhere has no backslash
    ('p="ab cd"', 'p=*** cd"', None),                    # the rule stopped inside the quotes
    ("c: s=ab12:cd3=; b=c", "c: ***", {"s=ab12:cd3=; b=c", "ab12:cd3="}),
    ("a=XY", "a=***", {"XY"}), ("a=XY", "b=***", None), ("a=XY", "a=", None),
])
def test_a_value_is_named_only_when_what_was_kept_fits_the_line_one_way(line, judged, want):
    told = km._values(line, judged)
    assert (told and told[0]) == want


# --- aa930a8b7049: the value before a rotation --------------------------------------------------------------------

@pytest.mark.parametrize("now", [BODY.replace(VALUE, OTHER), "no password here any more"])
def test_aa930a8b7049_a_replaced_password_stays_hidden_on_its_card(fake, now):
    card = _card("job", BODY)
    _sync()
    _edit(card, body=now)
    _sync()
    _comment(card, f"Before\n{VALUE}")
    _sync()
    _no_secret(fake)
    assert _bodies(fake) == [_cut("Before")] and _state(card) == lo.CONFIRMED
    step = cli("linear-unenrol")
    assert step["exit"] == 0, step
    _sync()
    _comment(card, f"I said\n{VALUE}")   # and after a re-enrolment of the board
    _sync()
    _no_secret(fake)
    assert _bodies(fake) == [_cut("Before"), _cut("I said")]


# --- f287b6075708: a comment on a card taken in from a person's issue ----------------------------------------------

def test_f287b6075708_a_comment_on_a_card_taken_in_from_linear_is_withheld_whole(fake):
    card = _taken_in(fake, "please hang it")
    note, seen = _comment(card, f"first\n{LINE}"), len(fake.requests)
    _sync(code=3)
    _no_secret(fake)
    assert fake.comments == {} and "CommentCreate" not in fake.ops()[seen:]
    assert [t[:3] for t in _witness()["withheld_texts"]["texts"]] == [[card, f"comment:{note}", SECRET]]
    assert fake.issues[NATIVE]["description"] == "please hang it"


# --- 448966e7bbd7: a comment that is in Linear without its index entry ---------------------------------------------

@pytest.mark.parametrize("profile", [None, "large", "split"])
@pytest.mark.parametrize("text", [f"one\nMention {OTHER}\n{LINE}", f"one\nMention {OTHER}"], ids=["masked", "in-full"])
def test_448966e7bbd7_a_comment_created_without_its_index_entry_keeps_its_form(fake, profile, text):
    if profile:
        _config(f"enrollment_profile: {profile}", drop="enrollment_profile")
    card = _card("job", "plain")
    _sync()
    _comment(card, text)
    fake.fail_alias["AttachmentCreate"] = "synthetic failure"
    assert cli("linear-sync")["exit"] == 3
    (sent,) = _bodies(fake)
    assert OTHER in sent and _state(card) == lo.PENDING
    _comment(card, f"now\nDB_PASSWORD={OTHER}")
    _sync()
    assert _bodies(fake) == sorted([sent, _cut("now")])
    assert (_state(card), _gate(card)) == (lo.CONFIRMED, None)


def test_448966e7bbd7_a_comment_without_its_index_entry_keeps_its_form_over_a_reenrolment(fake):
    card = _card("job", "plain")
    _sync()
    note = _comment(card, f"one\nMention {OTHER}\n{LINE}")
    fake.fail_alias["AttachmentCreate"] = "synthetic failure"
    assert cli("linear-sync")["exit"] == 3
    (sent,) = _bodies(fake)
    step = cli("linear-unenrol", "--name", f"comment:{note}")
    assert step["exit"] == 0, step
    _comment(card, f"now\nDB_PASSWORD={OTHER}")
    _sync()
    assert _bodies(fake) == sorted([sent, _cut("now")]) and _state(card) == lo.CONFIRMED


@pytest.mark.parametrize("profile", [None, "large", "split"])
def test_448966e7bbd7_a_comment_that_did_not_land_gets_its_new_form(fake, profile):
    if profile:
        _config(f"enrollment_profile: {profile}", drop="enrollment_profile")
    card = _card("job", "plain")
    _sync()
    _comment(card, f"one\nMention {OTHER}\n{LINE}")
    fake.fail_alias["CommentCreate"] = "synthetic failure"
    assert cli("linear-sync")["exit"] == 3 and fake.comments == {}
    seen = len(fake.requests)
    _comment(card, f"now\nDB_PASSWORD={OTHER}")
    _sync()
    assert _bodies(fake) == sorted([_cut("one"), _cut("now")])
    assert OTHER not in json.dumps(fake.requests[seen:]) and _state(card) == lo.CONFIRMED
    with contextlib.closing(kb.connect()) as conn:
        assert not conn.execute(f"SELECT 1 FROM {km.CREATING}").fetchone()


# --- 75442e493dc8, e435f1f27401: the original text put in Linear for its masked form ------------------------------

@pytest.mark.parametrize("profile", [None, "large", "split"])
@pytest.mark.parametrize("local", ["priority", "nothing"])
def test_75442e493dc8_e435f1f27401_the_original_text_for_a_mark_is_a_persons_edit(fake, profile, local):
    if profile:
        _config(f"enrollment_profile: {profile}", drop="enrollment_profile")
    card = _card("job", BODY)
    _sync()
    iid, masked = _iid(fake, card), SENT
    fake.person_edit(iid, description=BODY, title="a person's title")
    if local == "priority":
        _priority(card, 90)
    seen = len(fake.requests)
    _sync(code=3, clean=False)
    assert _gate(card) == lo.REFUSE_CONFLICT and _texts(card) == ("job", BODY)
    assert _reason(card) == ("person_edit title body" if local == "priority" else km.CHANGED)
    assert not {"IssueUpdate", "AttachmentCreate"} & set(fake.ops()[seen:])
    assert VALUE not in json.dumps(fake.requests[seen:])          # the hold comment does not quote it either
    step = cli("linear-release", card, "--stands", "person")
    assert step["exit"] == 2 and lo.REFUSE_MARK in step["stderr"] and _body(card) == BODY, step
    assert cli("linear-release", card, "--stands", "agent")["exit"] == 0
    _sync()
    assert (fake.issues[iid]["title"], fake.issues[iid]["description"]) == ("job", masked)
    assert _state(card) == lo.CONFIRMED and _body(card) == BODY


def test_the_text_a_person_wrote_out_before_its_masked_form_was_sent_is_not_imported_with_our_note(fake):
    card = _card("job", "plain")
    _sync()
    _edit(card, body=BODY)
    fake.person_edit(_iid(fake, card), description=BODY)
    _sync(code=3, clean=False)
    step = cli("linear-release", card, "--stands", "person")
    assert step["exit"] == 2 and lo.REFUSE_MARK in step["stderr"] and _body(card) == BODY, step


# --- c4ee68aa469b: a second edit by a person after a release for the agent ----------------------------------------

@pytest.mark.parametrize("first", ["beside the mark", "without the mark", "written out"])
@pytest.mark.parametrize("second", ["with the mark", "without the mark"])
def test_c4ee68aa469b_a_release_for_the_person_after_one_for_the_agent_keeps_the_hidden_rest(fake, first, second):
    card = _card("job", BODY)
    _sync()
    iid = _iid(fake, card)
    sent = fake.issues[iid]["description"]
    fake.person_edit(iid, description={"beside the mark": f"{sent}\nOne.", "without the mark": "One.",
                                       "written out": BODY}[first])
    _priority(card, 90)
    _sync(code=3, clean=False)
    assert cli("linear-release", card, "--stands", "agent")["exit"] == 0
    fake.person_edit(iid, description=f"{sent}\nTwo." if second == "with the mark" else "Two.")
    _sync(code=3, clean=False)
    assert _reason(card) == "person_edit body"
    step = cli("linear-release", card, "--stands", "person")
    if second == "with the mark":
        assert step["exit"] == 0 and _body(card) == BODY.replace("job.\n", "job.\n\nTwo.\n\n"), step
        _sync()
        assert fake.issues[iid]["description"] == f"{sent}\nTwo."
    else:
        assert step["exit"] == 2 and lo.REFUSE_MARK in step["stderr"] and _body(card) == BODY, step
        assert cli("linear-release", card, "--stands", "agent")["exit"] == 0
        _sync()
        assert fake.issues[iid]["description"] == sent
    assert _state(card) == lo.CONFIRMED
    _no_secret(fake)


def test_c4ee68aa469b_marks_that_may_stand_for_two_texts_are_refused_by_name(fake):
    card = _card("job", BODY)
    _sync()
    iid = _iid(fake, card)
    sent = fake.issues[iid]["description"]
    _edit(card, body="More.\n" + BODY.replace(VALUE, OTHER))
    fake.fail_alias["IssueUpdate"] = "synthetic failure"                 # the new text was about to go out
    assert cli("linear-sync")["exit"] == 3
    fake.person_edit(iid, description=f"{sent}\nOne.")
    _sync(code=3, clean=False)
    assert cli("linear-release", card, "--stands", "agent")["exit"] == 0
    fake.person_edit(iid, description=f"{sent}\nTwo.")
    _sync(code=3, clean=False)
    step = cli("linear-release", card, "--stands", "person")
    assert step["exit"] == 2 and lo.REFUSE_MARK in step["stderr"], step
    assert _body(card) == "More.\n" + BODY.replace(VALUE, OTHER)


# --- text on the mark's own line, and the first Prism round of hermes-agent#1753 -----------------------------------

@pytest.mark.parametrize("typed", [f"see {km.MARK}", f"{km.MARK} and more", f"- {km.MARK}"])
def test_text_typed_on_the_line_of_the_mark_holds_the_card(fake, typed):
    card = _card("job", BODY)
    _sync()
    iid = _iid(fake, card)
    fake.person_edit(iid, description=SENT.replace(km.MARK, typed))
    _sync(code=3, clean=False)
    assert _reason(card) == km.CHANGED and _gate(card) == lo.REFUSE_CONFLICT and _body(card) == BODY
    step = cli("linear-release", card, "--stands", "person")
    assert step["exit"] == 2 and lo.REFUSE_MARK in step["stderr"] and _body(card) == BODY, step
    fake.person_edit(iid, description=SENT)                                # put back, and it goes on
    assert cli("linear-release", card, "--stands", "agent")["exit"] == 0
    _sync()
    assert _state(card) == lo.CONFIRMED and _body(card) == BODY
    _no_secret(fake)


def test_1b70c2eb0f57_a_value_is_taken_as_it_stands_in_the_text(fake):
    assert "ab:__c" in km._matches('"password": "ab:__c"')[1]
    assert "https://ab" in km._matches('"password": "https://ab"')[1]


@pytest.mark.parametrize("line", ['"password": "{}"', "password: {}", "client_secret={}"])
@pytest.mark.parametrize("value", ["ab:__c", "ab://c"])
def test_1b70c2eb0f57_so_is_one_beside_an_address_elsewhere_in_the_text(fake, line, value):
    """The rules are asked a second time with every ``://`` replaced; that is undone where it was done, nowhere else."""
    text = f"one\nsee https://x.example/a\n{line.format(value)}\nDB_PASSWORD={VALUE}"
    assert km._matches(text)[1] == {value, VALUE}
    _, values, rests = km._matches(same := f"{line.format(value)} at https://y.example/b")
    assert value in values and all(rest in same for rest in rests)
    card = _card("job", text)
    _sync()
    _edit(card, body=f"one\ntwo\nUse {value} now")   # a short value, found again as it stands only
    _sync()
    assert fake.issues[_iid(fake, card)]["description"] == _cut("one\ntwo") and value not in fake.sent_text()


def _imported(card, body):
    """What the card would get for ``body`` in Linear, read as the transport reads it."""
    with contextlib.closing(kb.connect()) as conn:
        read = km.local_form(conn, card, "body", body, _body(card))
        return km.imported(conn, card, {"body": body if read is None else read}, kb.get_task(conn, card).body)["body"]


def test_3fa8209d30d7_a_value_found_while_an_edit_is_taken_in_stays_hidden(fake):
    card = _card("job", BODY)
    _sync()
    _edit(card, body=BODY.replace(VALUE, OTHER))
    assert _imported(card, SENT.replace("Fix", "Check")) == BODY.replace(VALUE, OTHER).replace("Fix", "Check")
    with contextlib.closing(kb.connect()) as conn:
        assert OTHER in km._values_hidden(conn, "card", card, "body")


def test_dc7601df44d3_an_edit_that_was_not_taken_in_leaves_nothing_that_undoes_a_later_one(fake):
    card, theirs = _card("job", BODY), SENT.replace("Fix", "Check")
    _sync()
    _imported(card, theirs)                                                # and the caller gave it up
    _edit(card, body=BODY + "\nBehind it.")
    assert _imported(card, theirs) == (BODY + "\nBehind it.").replace("Fix", "Check")


@pytest.mark.parametrize("theirs", [f"{SENT}\nOne.", SENT.replace("Fix", "Check")], ids=["below the mark", "above it"])
def test_e3d1add01d2b_a_mark_that_may_stand_for_two_texts_is_refused_though_one_is_the_cards_own(fake, theirs):
    card = _card("job", BODY)
    _sync()
    later = "More.\n" + BODY.replace(VALUE, OTHER) + "\nLast."
    _edit(card, body=later)
    fake.fail_alias["IssueUpdate"] = "synthetic failure"
    assert cli("linear-sync")["exit"] == 3
    fake.person_edit(_iid(fake, card), description=theirs)
    _sync(code=3, clean=False)
    step = cli("linear-release", card, "--stands", "person")
    assert step["exit"] == 2 and lo.REFUSE_MARK in step["stderr"] and _body(card) == later, step


def test_an_edit_behind_the_mark_too_long_to_be_masked_is_not_lost_when_the_persons_text_stands(fake):
    card = _card("job", BODY)
    _sync()
    fake.person_edit(_iid(fake, card), description=SENT.replace("Fix", "Check"))
    _priority(card, 90)
    _edit(card, body=BODY + "\nBehind it.")
    _sync(code=3, clean=False)
    later = f"{BODY}\nAPI_TOKEN={'ab' * km.LONG}"
    _edit(card, body=later)
    assert km.mask(later) is None and cli("linear-release", card, "--stands", "person")["exit"] == 0
    assert _body(card) == later.replace("Fix", "Check")
    cli("linear-sync")
    _no_secret(fake)
    assert "abababab" not in fake.sent_text()


def test_ccd21d5f6272_an_edit_behind_the_mark_that_may_have_no_mask_is_not_lost_when_the_persons_text_stands(fake):
    """The local text needs a mask and can have none (a copy of what it adds stands above): the conflict stays."""
    added = "WeS#kRD6V!" "JnLD2d"
    first = f"Fix the login job.\nit was {added.encode().hex()} before\n{LINE}"
    card = _card("job", first)
    _sync()
    iid = _iid(fake, card)
    fake.person_edit(iid, description=fake.issues[iid]["description"].replace("Fix", "Check"))
    _priority(card, 90)
    later = f"{first}\nand **{added}** too"
    _edit(card, body=later)
    _sync(code=3, clean=False)
    assert km.mask(later, (), math.inf) is None
    step = cli("linear-release", card, "--stands", "person")
    assert step["exit"] == 2 and _body(card) == later, step
    assert cli("linear-release", card, "--stands", "agent")["exit"] == 0 and _body(card) == later


def test_fcf8ecd4cacb_a_value_too_long_to_be_masked_stays_hidden_in_a_later_text(fake):
    value = "ab" * (km.LONG // 2 + 10)
    card = _card("job", f"Look here.\nDB_PASSWORD={value}")
    _sync(code=3)
    _edit(card, body=f"Look here.\nIt used {value}")
    _comment(card, f"and\n{value} again")
    _sync(code=3)
    assert value[:40] not in fake.sent_text() and _gate(card) == lo.REFUSE_PENDING
    _edit(card, body="Look here.")
    cli("linear-sync")
    assert fake.issues[_iid(fake, card)]["description"] == "Look here." and value[:40] not in fake.sent_text()


def test_ec0b16b27b97_a_new_value_beside_a_hidden_one_too_long_to_be_masked_stays_hidden_too(fake):
    """Withheld for the length of a value hidden before: what the text names beside it is recorded all the same."""
    value, new = "ab" * (km.LONG // 2 + 10), "Zq8vTn3k" "Lw5xRb7p"
    card = _card("job", f"Look here.\nDB_PASSWORD={value}")
    _sync(code=3)
    _edit(card, body=f"Look here.\nIt used {value}\nDB_PASSWORD={new}")
    cli("linear-sync")
    _edit(card, body=f"Look here.\nIt used {new}")
    cli("linear-sync")
    assert new not in fake.sent_text() and value[:40] not in fake.sent_text()


def test_ec0b16b27b97_a_text_that_passes_as_it_stands_gets_no_value_hidden_for_its_length(fake):
    """The match is in the view with addresses rewritten only: the body is sent, as without the key."""
    body = "Read https://example.org/docs\npass" "word: ab:__c" + " note" * 801
    card = _card("job", body)
    _sync()
    assert fake.issues[_iid(fake, card)]["description"] == body


def test_ba22c755b71e_a_text_without_a_mark_that_was_let_stand_is_no_masked_one_later(fake):
    card = _card("job", BODY)
    _sync()
    fake.person_edit(_iid(fake, card), description="Plain body.")
    _sync(code=3, clean=False)
    assert cli("linear-release", card, "--stands", "agent")["exit"] == 0
    _edit(card, body="Plain body.")
    _sync()
    assert _state(card) == lo.CONFIRMED and "masked_texts" not in _witness()


def test_ba22c755b71e_nor_is_one_with_a_mark_once_it_is_the_cards_own(fake, tmp_path, monkeypatch):
    """The row that says what the mark stood for is for the conflict: the card's own text hides nothing any more."""
    card, theirs = _card("job", BODY), f"{SENT}\nOne."
    _sync()
    iid = _iid(fake, card)
    fake.person_edit(iid, description=theirs)
    _priority(card, 90)
    _sync(code=3, clean=False)
    assert cli("linear-release", card, "--stands", "agent")["exit"] == 0
    _edit(card, body=theirs)
    _sync()
    assert _state(card) == lo.CONFIRMED and "masked_texts" not in _witness()
    fake.person_edit(iid, description=f"{theirs}\nTwo.")
    _sync()
    assert _body(card) == f"{theirs}\nTwo." and _state(card) == lo.CONFIRMED   # and nothing old comes back behind it
    with _cold(tmp_path, monkeypatch):
        matched()
        assert _show(card)["task"]["body"] == f"{theirs}\nTwo."


# --- the switch ---------------------------------------------------------------------------------------------------

def test_without_the_switch_no_table_of_the_masks_is_made(unswitched):
    card = _card("job", "plain")
    _comment(card, "a note")
    assert cli("linear-sync")["exit"] == 0 and len(unswitched.comments) == 1
    assert MUTATING & set(unswitched.ops())
    with contextlib.closing(kb.connect()) as conn:
        assert not [table for table in km.TABLES if sr._has(conn, table)]
