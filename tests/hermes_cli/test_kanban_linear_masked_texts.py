"""``masked_texts: true`` (t_1e895c38): a text only a secret pattern refuses goes to Linear with the rest of the matching
line replaced by a numbered mark, and a withheld comment no longer holds a claim. Real ``linear-sync``, ``--rebuild``,
``show`` and ``claim`` against the recorded GraphQL fake. Every value here is made up.
"""
from __future__ import annotations

import contextlib
import json
import sys

import pytest

from agent import redact
from hermes_cli import kanban_db as kb, kanban_linear_checkpoint as cp, kanban_linear_mask as km
from hermes_cli import kanban_linear_out as lo, kanban_linear_secret_release as sr, kanban_linear_transport as lt
from tests.hermes_cli import test_kanban_linear_checkpoint_withheld_texts as withheld_tests
from tests.hermes_cli import test_kanban_linear_secret_release as release_tests
from tests.hermes_cli.linear_fake import RecoveryLinear, RewritingLinear
from tests.hermes_cli.test_kanban_linear_checkpoint import matched, refused
from tests.hermes_cli.test_kanban_linear_checkpoint_bootstrap import _iid, _meta
from tests.hermes_cli.test_kanban_linear_checkpoint_withheld_texts import (
    BIG_COMMENT, LEGACY_KEYS, SECRET, _cold, _link, _path, _show, _witness)
from tests.hermes_cli.test_kanban_linear_real_board import FAKE_SECRET
from tests.hermes_cli.test_kanban_linear_secret_release import (
    MUTATING, OPAQUE, _card, _comment, _edit, _release, _state, _vault)
from tests.hermes_cli.test_kanban_linear_w5 import cli

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="fcntl board sync lock")

board, unswitched = release_tests.board, withheld_tests.unswitched   # fixtures

VALUE, OTHER = "Zq8vTn3kLw5xRb7p", "Hm4cYs9dGf2jWa6e"
LINE = f"DB_PASSWORD={VALUE} is in the old file"
BODY = f"Fix the login job.\n{LINE}\n\nThen restart it."
NOTE = f"measured twice\nthe header was Authorization: Basic {OTHER}\n\nboth passed"
PEM = "-----" "BEGIN PRIVATE KEY-----\nMIIBVgIBADANBgkqhkiG9w0BAQEFAASCAUAwggE8\n-----END PRIVATE KEY-----"


class RewritingRecovery(RewritingLinear, RecoveryLinear):
    pass


def _config(*lines, drop="masked_texts"):
    cfg = kb.kanban_home() / "config.yaml"
    kept = [line for line in cfg.read_text().splitlines() if drop not in line]
    cfg.write_text("\n".join([*kept, *(f"        {line}" for line in lines)]) + "\n")


@pytest.fixture
def fake(unswitched):
    _config("withheld_texts: true", "masked_texts: true")
    return unswitched


def _mark(n=1, m=1):
    return km.MARK.format(n, m)


def _texts(card):
    """The local title and body, without the ``origin:`` header Linear never sees."""
    with contextlib.closing(kb.connect()) as conn:
        task = kb.get_task(conn, card)
    return task.title, lo.split_body(task.body)[1]


def _body(card):
    return _texts(card)[1]


def _gate(card):
    with contextlib.closing(kb.connect()) as conn:
        return lo.linear_gate(conn).claim_refusal(conn, card)


def _sync(code=0, clean=True):
    step = cli("linear-sync")
    assert step["exit"] == code and ("checkpoint: confirmed" in step["stdout"]) is clean, step
    return step


def _priority(card, value):
    with contextlib.closing(kb.connect()) as conn, kb.write_txn(conn):
        conn.execute("UPDATE tasks SET priority = ? WHERE id = ?", (value, card))


def _no_secret(fake):
    assert not [v for v in (VALUE, OTHER) if v in fake.sent_text() + json.dumps([*fake.issues.values(), *fake.comments.values()])]


# --- the mask itself ----------------------------------------------------------------------------------------------

@pytest.mark.parametrize("text,want", [
    (BODY, f"Fix the login job.\n{_mark()}\n\nThen restart it."),
    (f"see DB_PASSWORD={VALUE} there", f"see {_mark()}"),
    (f"a\nx DB_PASSWORD={VALUE}\n\nb\ny API_TOKEN={OTHER} z\n\nc", f"a\nx {_mark(1, 2)}\n\nb\ny {_mark(2, 2)}\n\nc"),
    (f"run `job DB_PASSWORD={VALUE}` now", _mark()),                              # an open backtick takes the line
    (f"`job` DB_PASSWORD={VALUE}", f"`job` {_mark()}"),
    (f"at postgresql://app:{VALUE}@db.example/x now", f"at {_mark()}"),
    (f"set DB_PASSWORD={VALUE}, then\n\ntype {VALUE} there", f"set {_mark(1, 2)}\n\ntype {_mark(2, 2)}"),   # said again
    (f"{VALUE} is DB_PASSWORD={VALUE}\n\nok", f"{_mark()}\n\nok"),
    (f"Cookie: sid={VALUE}; b=c\n\nso {VALUE}", f"Cookie: {_mark(1, 2)}\n\nso {_mark(2, 2)}"),
    ("PIN is ab1\n\nDB_PASSWORD=ab1!\n\nthe cab12", f"PIN is {_mark(1, 2)}\n\n{_mark(2, 2)}\n\nthe cab12"),
    (f"| db | DB_PASSWORD={VALUE} |\n|---|---|\n| a | b |", f"| db | {_mark()}\n|---|---|\n| a | b |"),
    (f"- DB_PASSWORD={VALUE} is in Ace's file\n- next", f"- {_mark()}\n- next"),
    (f"```\nDB_PASSWORD={VALUE}\n```\nok", f"```\n{_mark()}\n```\nok"),
])
def test_the_matching_word_and_the_rest_of_its_line_are_marked(board, text, want):
    sent, hidden, _ = km.mask(text)
    assert sent == want and km._restored(sent, hidden) == text and redact.egress_rules(sent) == ()


@pytest.mark.parametrize("value", ["ab cd efgh ijkl mnop qrst uvwx", "ab cde.. ijkl mnop qrst uvwx"])
@pytest.mark.parametrize("line", ['  password: "{}"', '"api_key": "{}"', "secret: '{}'"])
def test_no_start_of_a_value_with_spaces_is_left_before_the_mark(board, line, value):
    text = "config:\n" + line.format(value)
    sent, *_ = km.mask(text)
    assert sent.startswith("config:\n") and "ab" not in sent.partition("\n")[2].replace(_mark(), "")


@pytest.mark.parametrize("text", ["plain", f"key {FAKE_SECRET}", f"DB_PASSWORD={VALUE}\n{PEM}", f"{LINE}\n{_mark()}",
                                  f"DB_PASSWORD='{VALUE}\n{OTHER}'", f"DB_PASSWORD={VALUE}\\\n{OTHER}",
                                  f'DB_PASSWORD="{VALUE}\\"x\n{OTHER}"', f"DB_PASSWORD='{VALUE}\\'x\n{OTHER}'",
                                  f'DB_PASSWORD="""{VALUE}\n{OTHER}"""', f"password: |\n  {OTHER}",
                                  f"password: >-  # folded\n\n  {OTHER}", f"password: !!str |\n{OTHER}",
                                  f"password: {VALUE}\n  {OTHER}", f"DB_PASSWORD=$(cat <<EOF\n{OTHER}\nEOF\n)",
                                  "DB_PASSWORD=filter"])
def test_no_mask_for_any_other_rule_a_text_that_has_a_mark_or_a_value_over_two_lines(board, text):
    assert km.mask(text) is None


def test_a_line_that_still_matches_is_marked_whole_and_a_text_that_still_does_is_withheld(board, monkeypatch):
    monkeypatch.setattr(redact, "egress_rules", lambda t: ("assignment",) if "hot" in t else ())
    monkeypatch.setattr(km, "_judged", lambda t: t.replace("hot", "***"))
    monkeypatch.setattr(km, "_cut", lambda line, judged: line.index("hot") + 3)   # a cut that leaves the match
    assert km.mask("a\nb hot c") == (f"a\n{_mark()}", ["b hot c"], ["hot"])
    monkeypatch.setattr(km, "_judged", lambda t: t)
    assert km.mask("a\nb hot c") is None


# --- the board ----------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("kind", [RecoveryLinear, RewritingRecovery])
@pytest.mark.parametrize("profile", [None, "large", "split"])
def test_masked_texts_are_confirmed_claimable_and_rebuilt_line_by_line(request, tmp_path, monkeypatch, kind, profile):
    monkeypatch.setattr(release_tests, "RecoveryLinear", kind)
    fake = request.getfixturevalue("fake")
    if profile:
        _config(f"enrollment_profile: {profile}", drop="enrollment_profile")
    title = f"Rotate API_TOKEN={OTHER}"
    card, child = _card(title, BODY), _card("child", "plain")
    note = _comment(card, NOTE)
    _link(card, child)
    step = _sync()
    assert "secret texts: released=0 refused=0 masked=3" in step["stdout"]
    _no_secret(fake)
    assert _meta(fake, card)["card"]["title"] == f"Rotate {_mark()}"
    assert _meta(fake, card)["card"]["src"] == f"Fix the login job.\n{_mark()}\n\nThen restart it."
    assert [c["body"] for c in fake.comments.values()] == [f"measured twice\n{_mark()}\n\nboth passed"]
    assert (_gate(card), _state(card), _body(card)) == (None, lo.CONFIRMED, BODY)
    names = [[card, "body", lo.text_hash(BODY), 1], [card, f"comment:{note}", lo.text_hash(NOTE), 1],
             [card, "title", lo.text_hash(title), 1]]
    assert _witness()["masked_texts"] == names

    before, seen = _path().read_bytes(), len(fake.requests)
    assert "secret texts" not in _sync()["stdout"]
    assert not MUTATING & set(fake.ops()[seen:]) and _path().read_bytes() == before

    with _cold(tmp_path, monkeypatch):
        matched()
        view = _show(card)
        assert view["task"]["title"] == f"Rotate {_mark()}"
        assert view["task"]["body"] == f"Fix the login job.\n{_mark()}\n\nThen restart it."
        assert [c["body"] for c in view["comments"]] == [f"measured twice\n{_mark()}\n\nboth passed"]
        assert view["recovery"]["masked_texts"] == [{"field": f, "lines": 1} for f in ("body", f"comment:{note}", "title")]
        assert "masked_texts" not in _show(child)["recovery"]
        assert f"Marked lines (their end was withheld by the send filter, not recovered): body (1), comment:{note} (1)" \
            in cli("show", card)["stdout"]

    _edit(card, body=BODY + "\nOne more line.")
    _priority(card, 90)
    _sync()
    _no_secret(fake)
    assert "One more line." in fake.issues[_iid(fake, card)]["description"] and _state(card) == lo.CONFIRMED
    assert cli("claim", child)["exit"] != 0 and cli("claim", card)["exit"] == 0


def test_a_change_of_the_hidden_part_alone_confirms_with_nothing_new_in_linear(fake):
    card = _card("job", BODY)
    _sync()
    sent = fake.issues[_iid(fake, card)]["description"]
    _edit(card, body=BODY.replace(VALUE, OTHER))
    _sync()
    _no_secret(fake)
    assert _state(card) == lo.CONFIRMED and fake.issues[_iid(fake, card)]["description"] == sent
    assert _witness()["masked_texts"] == [[card, "body", lo.text_hash(BODY.replace(VALUE, OTHER)), 1]]


@pytest.mark.parametrize("profile", [None, "large", "split"])
@pytest.mark.parametrize("change", ["title", "priority"])
def test_a_change_of_the_hidden_part_together_with_another_is_no_persons_edit(fake, profile, change):
    if profile:
        _config(f"enrollment_profile: {profile}", drop="enrollment_profile")
    card = _card("job", BODY)
    _sync()
    sent = fake.issues[_iid(fake, card)]["description"]
    _edit(card, body=BODY.replace(VALUE, OTHER))
    _edit(card, title="new title") if change == "title" else _priority(card, 90)
    _sync()
    _no_secret(fake)
    issue = fake.issues[_iid(fake, card)]
    assert (_state(card), _gate(card), issue["description"]) == (lo.CONFIRMED, None, sent)
    assert issue["title"] == ("new title" if change == "title" else "job")


def test_a_persons_title_is_still_held_when_the_hidden_part_changed_too(fake):
    card = _card("job", BODY)
    _sync()
    fake.person_edit(_iid(fake, card), title="a person's title")
    _edit(card, body=BODY.replace(VALUE, OTHER))
    with contextlib.closing(kb.connect()) as conn:
        out = lo.flush(conn, card, lo.linear_gate(conn).transport.bind(conn))
        reason = conn.execute("SELECT reason FROM kanban_linear_out_conflict WHERE key = ?", (card,)).fetchone()[0]
    assert (out.reason, reason) == ("person_edit", "person_edit title")   # the body is as it was sent


def test_size_caps_apply_after_masking(fake):
    cap = lt.REAL_TEXT_MAX_TITLE
    card = _card("T" * (cap - 100) + f" DB_PASSWORD={VALUE} " + "x" * 100, "plain")
    late = _card("T" * (cap - 30) + f" API_TOKEN={OTHER}", "plain")
    _sync(code=3)
    _no_secret(fake)
    assert _meta(fake, card)["card"]["title"] == "T" * (cap - 100) + f" {_mark()}"
    assert [t[:3] for t in _witness()["withheld_texts"]["texts"]] == [[late, "title", "egress:field_unapproved"]]


@pytest.mark.parametrize("text,vault", [(f"DB_PASSWORD={OPAQUE}", OPAQUE), (f"{LINE}\nkey {FAKE_SECRET}", None),
                                        (f"{LINE}\n{PEM}", None)])
def test_a_known_value_a_vendor_key_and_a_private_key_stay_withheld_whole(fake, text, vault):
    if vault:
        _vault(vault)
    body, good = _card("held", text), _card("good", "plain")
    note = _comment(good, text)
    _sync(code=3)
    _no_secret(fake)
    assert not [t for t in (OPAQUE, FAKE_SECRET, "MIIB", "withheld 1") if t in fake.sent_text()]
    assert [t[:3] for t in _witness()["withheld_texts"]["texts"]] == sorted(
        [[body, "body", SECRET], [good, f"comment:{note}", SECRET]])
    assert "masked_texts" not in _witness() and (_gate(body), _gate(good)) == (lo.REFUSE_PENDING, None)


def test_a_masked_text_whose_hidden_value_becomes_known_is_not_sent_again(fake):
    card = _card("job", f"start\nDB_PASSWORD={OPAQUE}")
    _sync()
    _vault(OPAQUE)
    _priority(card, 90)
    seen = len(fake.requests)
    _sync(code=3)
    assert not MUTATING & set(fake.ops()[seen:])
    assert [t[:3] for t in _witness()["withheld_texts"]["texts"]] == [[card, "body", SECRET]]
    assert "masked_texts" not in _witness()   # the rebuild gives a stub, so it names no marked line of it


def test_a_rule_tightened_after_a_text_was_sent_in_full_changes_nothing_about_it(fake, tmp_path, monkeypatch):
    with monkeypatch.context() as ctx:
        ctx.setattr(redact, "egress_rules", lambda text: ())
        card = _card("job", BODY)
        note = _comment(card, NOTE)
        _sync()
    assert VALUE in fake.issues[_iid(fake, card)]["description"]
    _comment(card, "a later note")
    _sync()
    _priority(card, 90)
    step = cli("linear-sync")   # refused as before the switch: the record would carry the full text again
    assert step["exit"] == 3 and f"card {card}: egress:secret_pattern:body" in step["stdout"], step
    with contextlib.closing(kb.connect()) as conn:
        assert km.confirmed(conn) == [] and not km.make(conn, "comment", str(note), "comment", NOTE)
        assert not conn.execute("SELECT 1 FROM kanban_linear_out_conflict").fetchone()
    assert "withheld 1 of 1" not in fake.sent_text()


# --- a person's edit ----------------------------------------------------------------------------------------------

@pytest.mark.parametrize("kind", [RecoveryLinear, RewritingRecovery])
def test_a_persons_edit_beside_a_mark_keeps_the_local_line(request, tmp_path, monkeypatch, kind):
    monkeypatch.setattr(release_tests, "RecoveryLinear", kind)
    fake = request.getfixturevalue("fake")
    card = _card(f"Rotate API_TOKEN={OTHER}", f"{BODY}\nsee DB_PASSWORD={OTHER}")
    _sync()
    iid = _iid(fake, card)
    text = fake.issues[iid]["description"]
    fake.person_edit(iid, description=f"Ace: first.\n\n{text}".replace("Then restart", "Then stop"))
    _sync()
    got = _body(card)
    assert got.startswith("Ace: first.") and LINE in got and f"see DB_PASSWORD={OTHER}" in got and "Then stop it." in got
    assert "withheld" not in got and _state(card) == lo.CONFIRMED and _gate(card) is None
    assert _texts(card)[0] == f"Rotate API_TOKEN={OTHER}"
    _no_secret(fake)
    seen = len(fake.requests)
    _sync()
    assert not MUTATING & set(fake.ops()[seen:]) and _body(card) == got
    with _cold(tmp_path, monkeypatch):
        matched()
        assert "Ace: first." in _show(card)["task"]["body"] and _mark(2, 2) in _show(card)["task"]["body"]
    _edit(card, body=got + "\nAgent: done.")                                     # and the card goes on as before
    _sync()
    _no_secret(fake)
    assert "Agent: done." in fake.issues[iid]["description"]


def test_a_persons_edit_of_the_title_keeps_a_masked_body_and_the_other_way_round(fake):
    card = _card(f"Rotate API_TOKEN={OTHER}", BODY)
    _sync()
    fake.person_edit(_iid(fake, card), title=f"Soon: rotate {_mark()}")
    _sync()
    assert _texts(card) == (f"Soon: rotate API_TOKEN={OTHER}", BODY)


def test_a_value_hidden_in_one_text_of_a_card_is_hidden_in_the_others(fake):
    full = _card("other", f"use {VALUE} there")                        # another card, no rule matches: as before
    card = _card(f"rotate {VALUE}", f"DB_PASSWORD={VALUE}\nAPI_PASSWORD=ab1!")
    _comment(card, f"I tried {VALUE} twice")
    _comment(card, f"now API_TOKEN={OTHER}")
    _comment(card, f"and {OTHER} works")
    _comment(card, f"first {VALUE}\n\nthen {OTHER}")                      # hidden in two different texts
    _comment(card, "ab1 is short")
    _sync()
    issue = fake.issues[_iid(fake, card)]
    assert issue["title"] == f"rotate {_mark()}" and _state(card) == lo.CONFIRMED and _gate(card) is None
    assert sorted(c["body"] for c in fake.comments.values()) == [
        f"I tried {_mark()}", "ab1 is short", f"and {_mark()}", f"first {_mark(1, 2)}\n\nthen {_mark(2, 2)}",
        f"now {_mark()}"]
    assert VALUE in fake.issues[_iid(fake, full)]["description"]


def test_a_mask_made_first_is_made_again_when_it_shows_a_value_hidden_after_it(fake):
    card = _card(f"{VALUE} rotate API_TOKEN={OTHER}", BODY)       # the title is masked first, the body hides VALUE
    _sync()
    _no_secret(fake)
    assert fake.issues[_iid(fake, card)]["title"] == _mark() and _state(card) == lo.CONFIRMED
    third = "Bw6nXe4tKq9sUv2z"
    _comment(card, f"{third} rotate\n\nfirst {VALUE}\n\nthen API_TOKEN={OTHER}")   # hidden: the title's, the body's
    _comment(card, f"DB_PASSWORD={third}")
    _sync()
    _no_secret(fake)
    assert third not in fake.sent_text() and sorted(c["body"] for c in fake.comments.values()) == [
        _mark(), f"{_mark(1, 3)}\n\nfirst {_mark(2, 3)}\n\nthen {_mark(3, 3)}"]


def test_a_value_hidden_in_a_later_comment_leaves_in_no_text_before_it(fake):
    card = _card(f"rotate {VALUE}", f"I tried {VALUE}")            # no rule matches these two
    _comment(card, f"and {VALUE} again")
    _comment(card, f"DB_PASSWORD={VALUE}")
    _sync()
    _no_secret(fake)
    issue = fake.issues[_iid(fake, card)]
    assert (issue["title"], issue["description"]) == (f"rotate {_mark()}", f"I tried {_mark()}")
    assert _state(card) == lo.CONFIRMED and _gate(card) is None


def test_a_mask_that_cannot_be_made_again_is_dropped_and_its_text_refused(fake):
    text = f"{VALUE} is \"open\nAPI_TOKEN={OTHER}"                 # the first line may go on: it can have no mark
    card = _card("job", text)
    _comment(card, f"DB_PASSWORD={VALUE}")
    for _ in range(2):
        _sync(code=3)
        _no_secret(fake)
        assert _gate(card) == lo.REFUSE_PENDING
    rows = json.loads(cli("linear-secrets", "--json")["stdout"])["texts"]
    assert [(r["field"], r["state"], r["releasable"]) for r in rows if r["field"] == "body"] == [("body", "refused", True)]
    assert _release(card)["exit"] == 0
    _sync()
    assert fake.issues[_iid(fake, card)]["description"] == text and _state(card) == lo.CONFIRMED


def test_a_text_linear_holds_in_full_is_left_alone_when_its_value_is_hidden_later(fake):
    card = _card(f"try {VALUE}", "plain")
    _comment(card, f"I tried {VALUE} twice")
    _sync()
    _edit(card, body=BODY)
    _sync()
    assert [c["body"] for c in fake.comments.values()] == [f"I tried {VALUE} twice"]
    issue = fake.issues[_iid(fake, card)]
    assert _state(card) == lo.CONFIRMED and VALUE not in issue["description"] and issue["title"] == f"try {VALUE}"
    assert [m[1] for m in _witness()["masked_texts"]] == ["body"]


@pytest.fixture
def prefixed(fake):
    """A card whose local body holds the hidden value in a line no rule matches any more: a person wrote before the mark."""
    card = _card("job", f"password={VALUE}")
    _sync()
    fake.person_edit(_iid(fake, card), description=f"Use {_mark()}")
    _sync()
    assert _body(card) == f"Use password={VALUE}" and redact.egress_rules(_body(card)) == ()
    return card


def test_a_value_once_hidden_stays_hidden_in_a_later_local_text(fake, prefixed):
    for more in ("\n\nDone.", f"\n\nDone.\nand {VALUE} again."):   # each from the record of the one before
        _edit(prefixed, body=f"Use password={VALUE}{more}")
        _sync()
        assert _state(prefixed) == lo.CONFIRMED and "Done." in fake.issues[_iid(fake, prefixed)]["description"]
    _no_secret(fake)
    assert fake.issues[_iid(fake, prefixed)]["description"] == f"Use {_mark(1, 2)}\n\nDone.\nand {_mark(2, 2)}"


def test_a_short_hidden_value_stays_hidden_in_its_own_field(fake):
    card = _card("job", "password=ab1!")
    _sync()
    fake.person_edit(_iid(fake, card), description=f"Use {_mark()}")
    _sync()
    _edit(card, body=_body(card) + "\n\nDone.")
    _sync()
    assert fake.issues[_iid(fake, card)]["description"] == f"Use {_mark()}\n\nDone." and "ab1" not in fake.sent_text()


@pytest.mark.parametrize("way", ["switch off", "no mask possible"])
def test_a_text_with_a_hidden_value_that_gets_no_mask_is_withheld_until_it_is_released(fake, prefixed, way):
    text = f"Use password={VALUE}\nDone."
    if way == "switch off":
        _config()
    else:
        text += f"\n{_mark()}"
    _edit(prefixed, body=text)
    seen = len(fake.requests)
    for _ in range(2):
        _sync(code=3)
        assert not MUTATING & set(fake.ops()[seen:]) and _gate(prefixed) == lo.REFUSE_PENDING
        assert [t[:3] for t in _witness()["withheld_texts"]["texts"]] == [[prefixed, "body", SECRET]]
    (row,) = json.loads(cli("linear-secrets", "--json")["stdout"])["texts"]
    assert (row["field"], row["state"], row["rules"], row["releasable"]) == ("body", "refused", [], True)
    _no_secret(fake)
    assert _release(prefixed)["exit"] == 0
    _sync()
    assert fake.issues[_iid(fake, prefixed)]["description"] == text and _state(prefixed) == lo.CONFIRMED


@pytest.mark.parametrize("change", ["deleted", "renumbered", "twice"])
def test_a_changed_or_missing_mark_holds_the_card_and_imports_nothing(fake, change):
    card = _card("job", BODY)
    _sync()
    iid = _iid(fake, card)
    sent = fake.issues[iid]["description"]
    new = {"deleted": "gone", "renumbered": _mark(1, 2), "twice": f"{_mark()}\n{_mark()}"}[change]
    fake.person_edit(iid, title="new title", description=sent.replace(_mark(), new))
    _sync(code=3, clean=False)
    with contextlib.closing(kb.connect()) as conn:
        reason = conn.execute("SELECT reason FROM kanban_linear_out_conflict WHERE key = ?", (card,)).fetchone()[0]
    assert (*_texts(card), reason) == ("job", BODY, km.CHANGED) and _gate(card) == lo.REFUSE_CONFLICT
    step = cli("linear-release", card, "--stands", "person")
    assert step["exit"] == 2 and lo.REFUSE_MARK in step["stderr"] and _body(card) == BODY, step
    if change == "deleted":   # the agent's text stands: Linear gets the mark back
        assert cli("linear-release", card, "--stands", "agent")["exit"] == 0
        _sync()
        assert fake.issues[iid]["description"] == sent and _body(card) == BODY
    else:                     # the person puts the mark back
        fake.person_edit(iid, description=sent + "\nand more")
        assert cli("linear-release", card, "--stands", "person")["exit"] == 0
        assert _body(card) == BODY + "\nand more"
        _sync()
    assert _state(card) == lo.CONFIRMED
    _no_secret(fake)


def test_a_cleared_masked_body_is_a_removed_mark(fake):
    card = _card("job", BODY)
    _sync()
    with contextlib.closing(kb.connect()) as conn:
        local = kb.get_task(conn, card).body
        assert km.imported(conn, card, {"body": None}, local) is None
        assert km.imported(conn, card, {"title": "new"}, local) == {"title": "new"}
    fake.person_edit(_iid(fake, card), description=None)
    cli("linear-sync")
    assert _body(card) == BODY


@pytest.mark.parametrize("edit", ["title", "body"])
def test_a_persons_edit_between_a_release_and_its_send_keeps_the_local_line(fake, edit):
    card = _card("job", BODY)
    _sync()
    iid = _iid(fake, card)
    new = {"title": "a person's title"} if edit == "title" else {
        "description": fake.issues[iid]["description"].replace("Then restart", "Then stop")}
    fake.person_edit(iid, **new)
    assert _release(card)["exit"] == 0
    cli("linear-sync")
    assert _gate(card) == lo.REFUSE_CONFLICT
    step = cli("linear-release", card, "--stands", "person")
    assert step["exit"] == 0, step
    want = ("a person's title", BODY) if edit == "title" else ("job", BODY.replace("Then restart", "Then stop"))
    assert _texts(card) == want
    _sync()
    _no_secret(fake)
    assert _state(card) == lo.CONFIRMED and _texts(card) == want
    (row,) = json.loads(cli("linear-secrets", "--json")["stdout"])["texts"]
    assert (row["state"], row["releasable"]) == ("masked", True)          # the edited card is released again, or not
    assert _release(card)["exit"] == 0
    _sync()
    assert fake.issues[iid]["description"] == want[1] and _state(card) == lo.CONFIRMED


def _conflict_comment(fake, card, body):
    fake.person_edit(_iid(fake, card), title="a person's title")
    _edit(card, body=body)
    said = []

    class Comments:
        def begin(self, _rid, text, worker_id):
            said.append(text)

    with contextlib.closing(kb.connect()) as conn:
        gate = lo.linear_gate(conn)
        out = lo.flush(conn, card, gate.transport.bind(conn), comments=Comments())
    assert (out.status, out.reason) == (lo.CONFLICT, "person_edit")
    (text,) = said
    return text


def test_a_conflict_comment_quotes_the_masked_form(fake):
    card = _card("job", BODY)
    _sync()
    text = _conflict_comment(fake, card, f"{BODY}\nAPI_TOKEN={OTHER}")
    assert VALUE not in text and OTHER not in text and "Then restart it." in text
    assert _mark(1, 2) in text and _mark(2, 2) in text and _mark() in text        # intended, and as found


def test_a_conflict_comment_without_a_masked_text_quotes_the_whole_local_body(unswitched):
    card = _card("job", "plain")
    assert cli("linear-sync")["exit"] == 0
    with contextlib.closing(kb.connect()) as conn:
        header = lo.split_body(kb.get_task(conn, card).body)[0]
    text = _conflict_comment(unswitched, card, f"{header}plain, edited")
    assert header and text.endswith(f"description, intended by the agent:\n{header}plain, edited\n"
                                    f"--- description, found in Linear:\n{header}plain")


# --- claims: no switch needed -------------------------------------------------------------------------------------

def _claims(card, child, iid):
    with contextlib.closing(kb.connect()) as conn:
        gate = lo.linear_gate(conn)
        return gate.claim_refusal(conn, card), gate.claim_refusal(conn, child), lo._blocker_refusal(conn, (iid,))


def test_a_withheld_comment_holds_no_claim_and_a_withheld_body_does(unswitched):
    fake = unswitched
    card, child = _card("good", "plain"), _card("child", "plain")
    _link(card, child)
    assert cli("linear-sync")["exit"] == 0
    with contextlib.closing(kb.connect()) as conn, kb.write_txn(conn):   # as a native blocker it must be done
        conn.execute("UPDATE tasks SET status = 'done' WHERE id = ?", (card,))
    note = _comment(card, NOTE)
    assert _claims(card, child, _iid(fake, card))[0] == lo.REFUSE_PENDING         # not judged yet
    assert cli("linear-sync")["exit"] == 3
    assert _claims(card, child, _iid(fake, card)) == (None, None, None) and _state(card) == lo.PENDING
    assert "linear_hold" not in json.loads(cli("show", child, "--json")["stdout"])
    _no_secret(fake)
    assert _release(card, f"comment:{note}")["exit"] == 0                         # released: it has to go out first
    assert _claims(card, child, _iid(fake, card)) == (lo.REFUSE_PENDING, lo.REFUSE_PARENT_PENDING, "linear_native_blocked")
    assert cli("linear-sync")["exit"] == 0 and _claims(card, child, _iid(fake, card)) == (None, None, None)
    _comment(card, BIG_COMMENT)                                                   # refused, but not as a secret
    assert cli("linear-sync")["exit"] == 3 and _gate(card) == lo.REFUSE_PENDING
    _edit(child, body=BODY)
    assert cli("linear-sync")["exit"] == 3 and _gate(child) == lo.REFUSE_PENDING


def test_an_edited_comment_that_was_withheld_holds_the_claim_until_it_is_judged(unswitched):
    card = _card("good", "plain")
    note = _comment(card, NOTE)
    assert cli("linear-sync")["exit"] == 3 and _gate(card) is None
    with contextlib.closing(kb.connect()) as conn, kb.write_txn(conn):
        conn.execute("UPDATE task_comments SET body = 'fine now' WHERE id = ?", (note,))
    assert _gate(card) == lo.REFUSE_PENDING
    assert cli("linear-sync")["exit"] == 0 and _gate(card) is None


# --- the operator's verbs -----------------------------------------------------------------------------------------

def test_linear_secrets_lists_masked_texts_and_a_release_sends_a_body_in_full(fake):
    card = _card("job", BODY)
    note = _comment(card, NOTE)
    _sync()
    got = json.loads(cli("linear-secrets", "--json")["stdout"])
    assert (got["released"], got["refused"], got["masked"]) == (0, 0, 2)
    assert [(t["field"], t["state"], t["releasable"]) for t in got["texts"]] == [
        ("body", "masked", True), (f"comment:{note}", "masked", False)]
    assert "released=0 refused=0 masked=2; no text is shown" in cli("linear-secrets")["stdout"]
    step = _release(card, f"comment:{note}")
    assert step["exit"] == 2 and "linear_text_masked" in step["stderr"], step
    assert _release(card)["exit"] == 0 and _state(card) == lo.PENDING
    _sync()
    assert fake.issues[_iid(fake, card)]["description"] == BODY and _state(card) == lo.CONFIRMED
    assert [m[1] for m in _witness()["masked_texts"]] == [f"comment:{note}"]
    assert json.loads(cli("linear-secrets", "--json")["stdout"])["released"] == 1


def test_a_masked_text_no_rule_matches_any_more_is_still_listed_and_released(fake, monkeypatch):
    card = _card("job", BODY)
    _sync()
    monkeypatch.setattr(redact, "egress_rules", lambda text: ())
    (row,) = json.loads(cli("linear-secrets", "--json")["stdout"])["texts"]
    assert (row["field"], row["rules"], row["state"], row["releasable"]) == ("body", [], "masked", True)
    assert _release(card)["exit"] == 0
    _sync()
    assert fake.issues[_iid(fake, card)]["description"] == BODY and _state(card) == lo.CONFIRMED


def test_a_text_released_before_the_first_send_goes_in_full(fake):
    card = _card("job", BODY)
    assert _release(card)["exit"] == 0
    _sync()
    assert fake.issues[_iid(fake, card)]["description"] == BODY and "masked_texts" not in _witness()


def test_a_dry_run_counts_the_masks_and_records_none(fake):
    card = _card("job", BODY)
    _sync()
    _comment(card, NOTE)
    step = cli("linear-sync", "--dry-run")
    assert step["exit"] == 0 and " masked=1" in step["stdout"] and "comments=1" in step["stdout"], step
    with contextlib.closing(kb.connect()) as conn:
        assert [r[0] for r in conn.execute(f"SELECT kind FROM {km.TABLE}")] == ["card"]


# --- the switch, the checkpoint, a re-enrolment -------------------------------------------------------------------

def test_texts_withheld_before_the_switch_go_out_masked_after_it(unswitched):
    card = _card("job", BODY)
    _comment(card, NOTE)
    assert cli("linear-sync")["exit"] == 3 and unswitched.issues == {}
    with contextlib.closing(kb.connect()) as conn:
        assert not sr._has(conn, km.TABLE)
    assert set(_witness()) == LEGACY_KEYS
    _config("masked_texts: true")
    _sync()
    _no_secret(unswitched)
    assert _state(card) == lo.CONFIRMED and set(_witness()) == LEGACY_KEYS | {"masked_texts"}
    _config()                                   # off again: no name in the checkpoint, and what was sent is still ours
    _sync()
    assert set(_witness()) == LEGACY_KEYS and _state(card) == lo.CONFIRMED
    _config("masked_texts: true")               # on again with nothing to send: the names are back
    _sync()
    assert set(_witness()) == LEGACY_KEYS | {"masked_texts"}
    _config()
    other = _card("late", BODY)
    assert cli("linear-sync")["exit"] == 3 and _state(other) == lo.PENDING


@pytest.mark.parametrize("value", ['"true"', "1", "null"])
def test_any_other_value_of_the_switch_is_refused_by_name(unswitched, value):
    _card("good", "plain")
    _config(f"masked_texts: {value}")
    step = cli("linear-sync")
    assert step["exit"] and "kanban.linear.boards.default.masked_texts must be a boolean" in step["stderr"], step


def test_an_as_of_checkpoint_names_what_linear_held(fake, tmp_path, monkeypatch):
    _config("checkpoint_as_of: true", drop="checkpoint_as_of")
    card = _card("job", BODY)
    note = _comment(card, NOTE)
    _sync()
    names = [[card, "body", lo.text_hash(BODY), 1], [card, f"comment:{note}", lo.text_hash(NOTE), 1]]
    assert _witness()["masked_texts"] == names
    late = _comment(card, f"later API_TOKEN={OTHER}")
    fake.fail_alias["CommentCreate"] = "synthetic failure"
    assert cli("linear-sync")["exit"] == 3
    assert _witness()["state"] == "clean" and _witness()["masked_texts"] == names    # masked, but not in Linear yet
    _sync()
    assert [m[1] for m in _witness()["masked_texts"]] == ["body", f"comment:{note}", f"comment:{late}"]
    with _cold(tmp_path, monkeypatch):
        assert "completeness=partial-as-of-checkpoint" in cli("linear-sync", "--rebuild")["stdout"]
        assert _show(card)["recovery"]["masked_texts"] == [
            {"field": f, "lines": 1} for f in ("body", f"comment:{note}", f"comment:{late}")]


def test_an_as_of_checkpoint_between_a_release_and_its_send_rebuilds_the_marked_text(fake, tmp_path, monkeypatch):
    _config("checkpoint_as_of: true", drop="checkpoint_as_of")
    card = _card("job", BODY)
    _sync()
    assert _release(card)["exit"] == 0
    fake.fail_alias.update(IssueUpdate="synthetic failure", AttachmentCreate="synthetic failure")
    assert cli("linear-sync")["exit"] == 3
    assert _witness()["state"] == "clean" and _state(card) == lo.PENDING
    with _cold(tmp_path, monkeypatch):
        step = cli("linear-sync", "--rebuild")
        assert "completeness=partial-as-of-checkpoint" in step["stdout"], step
        view = _show(card)
        assert _mark() in view["task"]["body"] and view["recovery"]["masked_texts"] == [{"field": "body", "lines": 1}]


@pytest.mark.parametrize("case", ["lines", "hash", "dropped"])
def test_an_altered_name_refuses_the_rebuild(fake, tmp_path, monkeypatch, case):
    _card("job", BODY)
    _sync()
    with _cold(tmp_path, monkeypatch) as path:
        obj = cp.read(path)
        if case == "dropped":
            del obj["masked_texts"]
        else:
            obj["masked_texts"][0][3 if case == "lines" else 2] = 2 if case == "lines" else "0" * 64
        cp._store(path, obj)
        refused("inventory does not match checkpoint")


def test_the_witness_rejects_a_malformed_field():
    good = ["t_0000000a", "body", "b" * 64, 1]
    assert cp._masked_ok([good]) and cp._masked_ok([good, [good[0], "comment:7", good[2], 3]])
    for bad in (None, {}, [], [good, good], [good[:3]], [["x", *good[1:]]], [[good[0], "author:7", *good[2:]]],
                [[*good[:2], "b", 1]], [[*good[:3], 0]], [[*good[:3], True]], [[good[0], "title", good[2], 1], good]):
        assert not cp._masked_ok(bad), bad


def test_a_reenrolled_board_still_knows_its_masked_and_its_full_texts(fake, monkeypatch):
    with monkeypatch.context() as ctx:
        ctx.setattr(redact, "egress_rules", lambda text: ())
        full = _card("full", "plain")
        _comment(full, NOTE)
        _sync()
    card = _card("job", BODY)
    _comment(card, NOTE)
    _sync()
    _config()                                         # off: withheld, so it has an id and never left
    late = _comment(card, f"later API_TOKEN={OTHER}")
    assert cli("linear-sync")["exit"] == 3
    step = cli("linear-unenrol", "--name", f"comment:{late}")
    assert step["exit"] == 0, step
    _config("masked_texts: true")
    seen = len(fake.requests)
    cli("linear-sync")
    cli("linear-sync")   # and once more, with the refusal of the full one written down
    assert [op for op in fake.ops()[seen:] if op in ("IssueCreate", "IssueUpdate", "CommentCreate")] == ["CommentCreate"]
    assert f"later {_mark()}" in [c["body"] for c in fake.comments.values()]
    assert (_state(card), _gate(card)) == (lo.CONFIRMED, None)
    with contextlib.closing(kb.connect()) as conn:   # the full one is still compared in full, never masked
        assert {m[1] for m in km.confirmed(conn) if m[0] == "card"} == {card}
        assert conn.execute(f"SELECT count(*) FROM {km.TABLE} WHERE kind = 'comment'").fetchone()[0] == 2
        assert not conn.execute("SELECT 1 FROM kanban_linear_out_conflict").fetchone()
