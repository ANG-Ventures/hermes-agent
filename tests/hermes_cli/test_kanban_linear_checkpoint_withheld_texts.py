"""The recovery checkpoint of a board with texts the send filter refuses (t_21816ec3).

A refused text never reaches Linear. The checkpoint certifies it by name (card, field, code, hash) instead of staying
pending, and a cold rebuild gives everything else back and reports each name. What the checkpoint does not name is
still a refused rebuild. Only a board with ``withheld_texts: true`` does this; the last tests are about that key. Real ``linear-sync``, ``--rebuild`` and ``show`` against the recorded GraphQL fake; made-up
texts and secrets only.
"""
from __future__ import annotations

import contextlib
import json
import sys
import uuid

import pytest

from tools import kanban_tools  # noqa: F401  (registers kanban_show)
from tools.registry import registry
from hermes_cli import kanban_db as kb, kanban_linear_checkpoint as cp, kanban_linear_out as lo
from hermes_cli import kanban_linear_transport as lt
from tests.hermes_cli.test_kanban_linear_checkpoint import cold, matched, refused
from tests.hermes_cli.test_kanban_linear_checkpoint_bootstrap import _iid, _meta
from tests.hermes_cli.test_kanban_linear_real_board import APPROVED, FAKE_SECRET
from tests.hermes_cli.test_kanban_linear_secret_release import (  # noqa: F401  (board: the fixture)
    OPAQUE, _card, _comment, _edit, _release, _vault, board)
from tests.hermes_cli.test_kanban_linear_transport import NS, TEAM
from tests.hermes_cli.test_kanban_linear_w5 import cli

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="fcntl board sync lock")

SIZE, SECRET = "egress:field_unapproved", "egress:secret_pattern"
BIG_TITLE, BIG_BODY, BIG_COMMENT = "t" * 513, "b" * 50_001, "c" * 20_001
KEYED = f"the example key is {FAKE_SECRET}"
LEGACY_KEYS = {"version", "scope", "incarnation", "file", "generation", "state", "digest", "serial"}


@pytest.fixture
def unswitched(board):  # noqa: F811
    cfg = kb.kanban_home() / "config.yaml"
    cfg.write_text(cfg.read_text() + "        recovery_checkpoint: true\n        send: deferred\n")
    return board


def _switch(value=None):
    """``withheld_texts: <value>`` in the board's entry; None: no such key."""
    cfg = kb.kanban_home() / "config.yaml"
    lines = [line for line in cfg.read_text().splitlines() if "withheld_texts" not in line]
    cfg.write_text("\n".join(lines + ([f"        withheld_texts: {value}"] if value is not None else [])) + "\n")


@pytest.fixture
def fake(unswitched):
    _switch("true")
    return unswitched


def _path():
    return cp._path(kb.kanban_db_path().resolve())


def _witness():
    return cp.read(_path())


def _link(parent, child, kind="blocks"):
    with contextlib.closing(kb.connect()) as conn:
        kb.link_tasks(conn, parent, child, kind=kind)


def _sync(clean=True):
    step = cli("linear-sync")
    assert ("checkpoint: confirmed" in step["stdout"]) is clean, step
    assert _witness()["state"] == ("clean" if clean else "pending")
    return step


def _show(card):
    """``show`` by CLI and by the worker tool: the same answer."""
    step = cli("show", card, "--json")
    assert step["exit"] == 0, step
    view = json.loads(step["stdout"])
    assert json.loads(registry.dispatch("kanban_show", {"board": "default", "task_id": card})) == view
    return view


def _names(view):
    return [(t["field"], t["code"]) for t in view["recovery"].get("withheld_texts", [])]


@contextlib.contextmanager
def _cold(tmp_path, monkeypatch, name="blank"):
    """A home that holds only the config and the witness."""
    with monkeypatch.context() as ctx:
        (tmp_path / name).mkdir()
        yield cold(tmp_path / name, ctx)


def _board():
    """good (one plain, one oversize and one keyed comment) and child go; titled and bodied are refused, titled with a
    comment, a link from good and a link to child."""
    ids = {"good": _card("good", "plain"), "titled": _card(BIG_TITLE, "fine"), "bodied": _card("bodied", BIG_BODY),
           "child": _card("child", "plain")}
    ids["plain"], ids["big"], ids["keyed"] = (_comment(ids["good"], t) for t in ("one note", BIG_COMMENT, KEYED))
    ids["behind"] = _comment(ids["titled"], "waits for its card")
    _link(ids["titled"], ids["child"])
    _link(ids["good"], ids["titled"], kind="derived-from")
    return ids


def _four(ids):
    return sorted([[ids["titled"], "title", SIZE, lo.text_hash(BIG_TITLE)], [ids["bodied"], "body", SIZE, lo.text_hash(BIG_BODY)],
                   [ids["good"], f"comment:{ids['big']}", SIZE, lo.text_hash(BIG_COMMENT)],
                   [ids["good"], f"comment:{ids['keyed']}", SECRET, lo.text_hash(KEYED)]])


def test_refused_texts_are_certified_by_name_and_everything_else_is_rebuilt(fake, tmp_path, monkeypatch):
    ids = _board()
    step = _sync()
    assert step["exit"] == 3 and f" withheld_texts=4 ({SIZE}=3, {SECRET}=1); projected" in step["stdout"], step
    held = _witness()["withheld_texts"]
    assert held == {"codes": {SIZE: 3, SECRET: 1}, "texts": _four(ids),
                    "waiting": {ids["titled"]: {"comments": [ids["behind"]], "links": [ids["good"]]}},
                    "issues": {}}
    # Nothing about the refusal changed: not sent, and not claimable.
    assert not [t for t in (BIG_TITLE, BIG_BODY, BIG_COMMENT, FAKE_SECRET) if t in fake.sent_text()]
    with contextlib.closing(kb.connect()) as conn:
        gate = lo.linear_gate(conn)
        assert [gate.claim_refusal(conn, ids[n]) for n in ("titled", "bodied", "good", "child")] == [
            lo.REFUSE_PENDING, lo.REFUSE_PENDING, lo.REFUSE_PENDING, lo.REFUSE_PARENT_PENDING]

    with _cold(tmp_path, monkeypatch):
        out = matched()["stdout"]
        assert "staged=4 comments=1 active_links=1 " in out and " withheld_texts=4 " in out, out
        lines = out.splitlines()
        for card, field, code, _ in _four(ids):
            assert f"withheld text: {card} {field} {code}" + (
                "" if ":" in field else "; the card is a stub") in lines, out
        assert f"withheld behind {ids['titled']}: comments=1 links=1" in lines
        assert not kb.kanban_db_path().exists()

        good, child, titled, bodied = (_show(ids[n]) for n in ("good", "child", "titled", "bodied"))
        assert (good["task"]["title"], good["task"]["body"]) == ("good", "plain") and "stub" not in good["recovery"]
        assert [(c["id"], c["body"]) for c in good["comments"]] == [(ids["plain"], "one note")]
        assert _names(good) == [(f"comment:{ids['big']}", SIZE), (f"comment:{ids['keyed']}", SECRET)]
        assert child["parent_links"] == [{"id": ids["titled"], "kind": "blocks"}] and _names(child) == []
        for stub, name in ((titled, "title"), (bodied, "body")):
            assert (stub["task"]["title"], stub["task"]["body"]) == (cp.STUB_TITLE, None) and stub["comments"] == []
            assert stub["recovery"]["stub"] is True and _names(stub) == [(name, SIZE)]
            assert stub["task"]["status"] == "blocked" and stub["stage"]["issue_id"] is None
            assert stub["recovery"]["record"]["availability"] == "unknown"
        assert titled["recovery"]["waiting_comments"] == [ids["behind"]]
        assert titled["recovery"]["waiting_parents"] == [ids["good"]]
        text = cli("show", ids["titled"])["stdout"]
        assert "Body: (withheld)" in text and f"title ({SIZE})" in text and "(none in Linear)" in text
        assert f"comments {ids['behind']}; links from {ids['good']}" in text
        assert f"comment:{ids['keyed']} ({SECRET})" in cli("show", ids["good"])["stdout"]


def test_the_set_shrinks_with_each_released_or_edited_text_and_is_no_field_when_empty(fake, tmp_path, monkeypatch):
    ids = _board()
    _sync()
    before = _path().read_bytes()
    assert cli("linear-sync")["exit"] == 3 and _path().read_bytes() == before     # an idle sync writes no witness

    assert _release(ids["good"], f"comment:{ids['keyed']}")["exit"] == 0
    assert f" withheld_texts=3 ({SIZE}=3); " in _sync()["stdout"] and KEYED in fake.sent_text()
    assert _witness()["withheld_texts"]["texts"] == [t for t in _four(ids) if t[2] == SIZE]
    with _cold(tmp_path, monkeypatch):
        assert " withheld_texts=3 " in matched()["stdout"]
        assert [c["body"] for c in _show(ids["good"])["comments"]] == ["one note", KEYED]

    _edit(ids["titled"], title="short enough")
    assert _witness()["state"] == "pending" and "withheld_texts" not in _witness()
    _sync()
    assert [t[1] for t in _witness()["withheld_texts"]["texts"]] == [f for _, f, c, _ in _four(ids) if c == SIZE and f != "title"]
    assert _witness()["withheld_texts"]["waiting"] == {}
    _edit(ids["bodied"], body="short enough")
    with contextlib.closing(kb.connect()) as conn, kb.write_txn(conn):
        conn.execute("UPDATE task_comments SET body = 'short enough' WHERE id = ?", (ids["big"],))
    assert cli("linear-sync")["exit"] == 0
    assert set(_witness()) == LEGACY_KEYS                                        # the format from before the field
    with _cold(tmp_path, monkeypatch, "blank2"):
        out = matched()["stdout"]
        assert "staged=4 comments=4 active_links=2 " in out and " withheld_texts=0 " in out, out
        assert _show(ids["titled"])["task"]["title"] == "short enough"


@pytest.mark.parametrize("gone", ["comment", "card"])
def test_a_text_the_witness_does_not_name_is_still_a_refused_rebuild(fake, tmp_path, monkeypatch, gone):
    ids = _board()
    _sync()
    if gone == "comment":
        meta = _meta(fake, ids["good"])["comments"]
        del fake.comments[meta.pop(str(ids["plain"]))["id"]]
    else:
        del fake.issues[_iid(fake, ids["child"])]
    with _cold(tmp_path, monkeypatch):
        refused("inventory does not match checkpoint")


@pytest.mark.parametrize("case", ["hash", "code", "field", "dropped", "all_dropped", "waiting"])
def test_an_altered_certificate_refuses_the_rebuild(fake, tmp_path, monkeypatch, case):
    ids = _board()
    _sync()
    with _cold(tmp_path, monkeypatch) as path:
        obj = cp.read(path)
        held = obj["withheld_texts"]
        if case == "hash":
            held["texts"][0][3] = "0" * 64
        elif case == "code":
            held["texts"][0][2] = "egress:other"
            held["codes"] = {code: [t[2] for t in held["texts"]].count(code) for _, _, code, _ in held["texts"]}
        elif case == "field":   # name the comment that is in Linear instead
            next(t for t in held["texts"] if t[1] == f"comment:{ids['big']}")[1] = f"comment:{ids['plain']}"
            held["texts"].sort()
        elif case == "dropped":
            gone = next(t for t in held["texts"] if t[2] == SECRET)
            held["texts"].remove(gone)
            del held["codes"][SECRET]
        elif case == "all_dropped":
            del obj["withheld_texts"]
        else:
            held["waiting"] = {}
        cp._store(path, obj)
        refused("missing endpoint" if case == "all_dropped" else "inventory does not match checkpoint")


def test_only_refused_texts_excuse_what_is_not_sent(fake):
    ids = _board()
    _sync()
    # A send that fails is no refusal: the checkpoint waits, refused texts beside it or not.
    late = _comment(ids["good"], "second note")
    fake.fail_alias["CommentCreate"] = "synthetic failure"
    step = _sync(clean=False)
    assert "checkpoint: unavailable: local changes, pause or conflicts remain" in step["stdout"], step
    refused("checkpoint is pending")
    _sync()
    assert str(late) in _meta(fake, ids["good"])["comments"]
    # Stores that cannot be read say nothing about a text.
    _comment(ids["good"], "third note")
    classes = kb.kanban_home() / "config" / "secret-classes.json"
    classes.rename(classes.with_suffix(".off"))
    assert lt.sr.UNREADABLE in _sync(clean=False)["stdout"]
    classes.with_suffix(".off").rename(classes)
    _sync()
    # A person's edit in Linear is a conflict, not a refusal.
    fake.person_edit(_iid(fake, ids["child"]), description="a person's text")
    _edit(ids["child"], body="an agent's text")
    _sync(clean=False)


def test_a_size_refusal_is_not_certified_while_the_secret_stores_cannot_be_read(fake):
    card = _card("good", "plain")
    assert _sync()["exit"] == 0
    classes = kb.kanban_home() / "config" / "secret-classes.json"
    classes.rename(classes.with_suffix(".off"))
    _comment(card, BIG_COMMENT)   # refused for its size before any store is asked
    assert lt.sr.UNREADABLE in _sync(clean=False)["stdout"]
    classes.with_suffix(".off").rename(classes)
    _sync()
    assert [t[2] for t in _witness()["withheld_texts"]["texts"]] == [SIZE]


def test_a_sent_card_whose_new_text_is_refused_is_a_stub_and_keeps_its_comments(fake, tmp_path, monkeypatch):
    card, other = _card("first title", "first body"), _card("other", "plain")
    sent = _comment(card, "sent before")
    assert _sync()["exit"] == 0
    _link(other, card)
    _edit(card, body=BIG_BODY)
    late = _comment(card, "after the refused edit")
    _sync()
    assert _witness()["withheld_texts"]["texts"] == [[card, "body", SIZE, lo.text_hash(BIG_BODY)]]
    assert _witness()["withheld_texts"]["waiting"] == {card: {"comments": [late], "links": []}}   # the link was sent
    # What Linear still shows for a named card is never taken as its text, changed there or not.
    fake.issues[_iid(fake, card)]["title"] = "changed in linear"
    with _cold(tmp_path, monkeypatch):
        matched()
        view = _show(card)
        assert (view["task"]["title"], view["task"]["body"]) == (cp.STUB_TITLE, None)
        assert view["stage"]["issue_id"] == _iid(fake, card) and "first body" not in json.dumps(view)
        assert [c["id"] for c in view["comments"]] == [sent] and view["recovery"]["waiting_comments"] == [late]
        assert view["parents"] == [other]
    fake.issues[_iid(fake, card)]["title"] = "first title"
    _edit(card, body="second body")
    assert cli("linear-sync")["exit"] == 0 and set(_witness()) == LEGACY_KEYS
    with _cold(tmp_path, monkeypatch, "blank2"):
        matched()
        assert _show(card)["task"]["body"] == "second body" and len(_show(card)["comments"]) == 2


def test_an_older_or_unconfirmed_copy_in_linear_of_a_named_comment_is_not_restored(fake, tmp_path, monkeypatch):
    card = _card("good", "plain")
    comment = _comment(card, "first text")
    _sync()
    with contextlib.closing(kb.connect()) as conn, kb.write_txn(conn):
        conn.execute("UPDATE task_comments SET body = ? WHERE id = ?", (KEYED, comment))
    _sync()
    assert str(comment) in _meta(fake, card)["comments"]
    with _cold(tmp_path, monkeypatch):
        matched()
        view = _show(card)
        assert view["comments"] == [] and _names(view) == [(f"comment:{comment}", SECRET)]
        assert view["recovery"]["unbound_comments"] == 1


def test_a_text_sent_before_its_value_became_known_is_still_in_linear_and_restored(fake, tmp_path, monkeypatch):
    card, other = _card("good", "plain"), _card("other", "plain")
    comment = _comment(card, f"it is {OPAQUE}")
    body = _card("holder", f"it is {OPAQUE}")
    assert _sync()["exit"] == 0
    _vault(OPAQUE)
    _comment(other, "a later note")
    assert _sync()["exit"] == 0 and "withheld_texts" not in _witness()
    # Its card's record cannot be written again, so a new comment on it waits: then the card is named.
    late = _comment(body, "cannot be indexed")
    _sync()
    held = _witness()["withheld_texts"]
    assert [t[:3] for t in held["texts"]] == [[body, "body", SECRET]]
    assert held["waiting"] == {body: {"comments": [late], "links": []}}
    with _cold(tmp_path, monkeypatch):
        matched()
        assert [c["id"] for c in _show(card)["comments"]] == [comment]
        assert _show(body)["recovery"]["stub"] is True


def test_a_released_text_leaves_the_names_while_another_text_still_holds_its_card(fake, tmp_path, monkeypatch):
    card = _card(BIG_TITLE, KEYED)
    _sync()
    assert [t[1:3] for t in _witness()["withheld_texts"]["texts"]] == [["body", SECRET], ["title", SIZE]]
    assert _release(card)["exit"] == 0
    _sync()   # nothing is sent and no generation moves, and still the names are new
    assert [t[1:3] for t in _witness()["withheld_texts"]["texts"]] == [["title", SIZE]]
    with _cold(tmp_path, monkeypatch):
        matched()
        assert _names(_show(card)) == [("title", SIZE)]


@pytest.mark.parametrize("door", ["linear-sync", "claim", "no transport"])
def test_a_failed_retry_of_a_released_comment_drops_the_clean_witness_first(fake, tmp_path, monkeypatch, door):
    card = _card("good", "plain")
    comment = _comment(card, KEYED)
    _sync()
    assert _release(card, f"comment:{comment}")["exit"] == 0
    before = _path().read_bytes()
    if door == "no transport":   # nothing can be sent, so what Linear holds is still what the witness says
        with contextlib.closing(kb.connect()) as conn:
            assert lo.flush(conn, card, lo._Unavailable("no token")).status == lo.PENDING
        assert _path().read_bytes() == before
        return
    fake.fail_alias["CommentCreate"] = "synthetic failure"
    if door == "claim":   # publishes nothing itself
        assert cli("claim", card)["exit"] != 0
    else:
        assert "checkpoint: unavailable" in cli("linear-sync")["stdout"]
    assert not fake.fail_alias and set(_witness()) == LEGACY_KEYS and _witness()["state"] == "pending"
    with _cold(tmp_path, monkeypatch):
        refused("checkpoint is pending")
    assert cli("linear-sync")["exit"] == 0 and _witness()["state"] == "clean"


@pytest.mark.parametrize("case", ["comment", "link", "link after the edit"])
def test_a_failed_send_that_no_refused_text_stopped_is_not_said_to_wait(fake, tmp_path, monkeypatch, case):
    card, other = _card("good", "plain"), _card("other", "plain")
    assert _sync()["exit"] == 0
    if case == "comment":
        _comment(card, "goes out on the card's old record")
    elif case == "link":
        _link(other, card)
    _edit(card, body=BIG_BODY)
    if case == "link after the edit":   # sent for its other card
        _link(other, card, kind="derived-from")
    fake.fail_alias["CommentCreate" if case == "comment" else "AttachmentCreate"] = "synthetic failure"
    assert "checkpoint: unavailable: local changes, pause or conflicts remain" in _sync(clean=False)["stdout"]
    assert not fake.fail_alias
    _sync()
    assert _witness()["withheld_texts"]["waiting"] == {}
    with _cold(tmp_path, monkeypatch):
        matched()
        view = _show(card)
        assert (len(view["comments"]), len(view["parents"])) == ((1, 0) if case == "comment" else (0, 1))


def test_a_link_behind_two_refused_cards_waits(fake, tmp_path, monkeypatch):
    card, other = _card("good", "plain"), _card("other", "plain")
    assert _sync()["exit"] == 0
    _edit(card, body=BIG_BODY)
    _edit(other, body=BIG_BODY)
    _link(other, card, kind="derived-from")   # a gating link would revise the card after it
    _sync()
    assert _witness()["withheld_texts"]["waiting"] == {card: {"comments": [], "links": [other]}}
    with _cold(tmp_path, monkeypatch):
        matched()
        assert _show(card)["recovery"]["waiting_parents"] == [other]


def test_an_unchanged_text_that_stops_its_cards_record_is_named(fake, tmp_path, monkeypatch):
    card = _card("good", f"it is {OPAQUE}")
    assert _sync()["exit"] == 0
    _vault(OPAQUE)
    with contextlib.closing(kb.connect()) as conn, kb.write_txn(conn):
        conn.execute("UPDATE tasks SET priority = 90 WHERE id = ?", (card,))
    assert _sync()["exit"] == 3   # the record carries the text again
    assert [t[:3] for t in _witness()["withheld_texts"]["texts"]] == [[card, "body", SECRET]]
    with _cold(tmp_path, monkeypatch):
        matched()
        assert _show(card)["recovery"]["stub"] is True
    _edit(card, body="plain")
    assert cli("linear-sync")["exit"] == 0 and set(_witness()) == LEGACY_KEYS


def test_the_issue_of_a_stub_that_was_sent_must_still_be_in_linear(fake, tmp_path, monkeypatch):
    sent, never, _ = _card("sent", "plain"), _card("never sent", BIG_BODY), _card("other", "plain")
    lost = _card("lost", "plain")
    _sync()
    _edit(sent, body=BIG_BODY)
    _edit(lost, body=BIG_BODY)
    _sync()
    issues = {card: _iid(fake, card) for card in (sent, lost)}
    assert _witness()["withheld_texts"]["issues"] == issues and never not in issues
    with _cold(tmp_path, monkeypatch):
        assert "staged=4 " in matched()["stdout"]
        del fake.issues[issues[lost]]
        refused(f"card {lost}: its issue {issues[lost]} is missing")


def test_an_issue_whose_create_was_never_confirmed_is_not_required(fake, tmp_path, monkeypatch):
    card, _ = _card("good", "plain"), _card("other", "plain")
    fake.lose.add("WriteBatch")
    with monkeypatch.context() as ctx:   # the create landed; neither its reply nor a read-back came
        ctx.setattr(lt.LinearTransport, "read_attempts", lambda self: 0)
        _sync(clean=False)
    _edit(card, body=BIG_BODY)
    _sync()
    assert _iid(fake, card) and _witness()["withheld_texts"]["issues"] == {}
    with _cold(tmp_path, monkeypatch):
        matched()
        assert _show(card)["stage"]["issue_id"] == _iid(fake, card)


def test_a_refused_author_label_is_named_like_the_release_verb_names_it(fake, tmp_path, monkeypatch):
    cfg = kb.kanban_home() / "config.yaml"
    cfg.write_text(cfg.read_text() + f'        comment_attribution: {{approved_ref: "{APPROVED}", team_id: {TEAM}, '
                                     f"namespace: {NS}}}\n")
    card = _card("good", "plain")
    comment = _comment(card, "fine", author=FAKE_SECRET)
    _sync()
    assert _witness()["withheld_texts"]["texts"] == [[card, f"author:{comment}", SECRET, lo.text_hash(FAKE_SECRET)]]
    with _cold(tmp_path, monkeypatch):
        matched()
        assert _show(card)["comments"] == [] and FAKE_SECRET not in json.dumps(_show(card))
    assert _release(card, f"author:{comment}")["exit"] == 0
    assert cli("linear-sync")["exit"] == 0 and set(_witness()) == LEGACY_KEYS


def test_a_known_author_label_holds_its_comment_also_without_attribution(fake):
    card = _card("good", "plain")
    _vault(OPAQUE)
    first = _comment(card, OPAQUE)
    _sync()                                                                      # refused, so written down as known
    second = _comment(card, "fine", author=OPAQUE)
    _sync()
    assert "fine" not in [c["body"] for c in fake.comments.values()]             # the flush refuses it for its label
    assert [t[1:3] for t in _witness()["withheld_texts"]["texts"]] == [
        [f"author:{second}", SECRET], [f"comment:{first}", SECRET]]


def test_a_bootstrap_certifies_the_same_names(fake, tmp_path, monkeypatch):
    ids = _board()
    _sync()
    ordinary = _witness()["withheld_texts"]
    with contextlib.closing(kb.connect()) as conn:
        with kb.write_txn(conn):
            conn.execute(f"DELETE FROM {cp.PROOF}")                              # as an enrollment from before receipts
        cp.invalidate(conn)
    step = cli("linear-sync", "--checkpoint-bootstrap")
    assert step["exit"] == 0 and " withheld_texts=4 " in step["stdout"], step
    assert _witness()["withheld_texts"] == ordinary
    with _cold(tmp_path, monkeypatch):
        assert " withheld_texts=4 " in matched()["stdout"]
        assert _show(ids["titled"])["recovery"]["stub"] is True


def test_the_witness_rejects_a_malformed_field(tmp_path):
    card, stub, digest = "t_0000000a", "t_0000000b", "b" * 64
    base = {"version": cp.FORMAT, "scope": ["default", "w", "t", "n"], "incarnation": "1" * 32, "file": [1, 1],
            "generation": 1, "state": "clean", "digest": "a" * 64, "serial": "2" * 32}
    good = {"codes": {SIZE: 1, SECRET: 1}, "texts": [[card, "comment:5", SECRET, digest], [stub, "title", SIZE, digest]],
            "waiting": {stub: {"comments": [7, 9], "links": [card]}},
            "issues": {stub: str(uuid.UUID(int=1))}}
    path = tmp_path / "w"

    def write(held, **over):
        path.write_text(json.dumps({**base, "withheld_texts": held, **over}))

    write(good)
    assert cp.read(path)["withheld_texts"] == good
    bad = [None, {}, {**good, "extra": 1}, {**good, "texts": []}, {**good, "codes": {SIZE: 2}},
           {**good, "codes": {SIZE: 1, SECRET: True}}, {**good, "texts": good["texts"][::-1]},
           {**good, "waiting": {card: {"comments": [7], "links": []}}},           # only a refused card is waited for
           {**good, "waiting": {stub: {"comments": [], "links": []}}},
           {**good, "waiting": {stub: {"comments": [9, 7], "links": []}}},
           {**good, "waiting": {stub: {"comments": ["7"], "links": []}}},
           {**good, "waiting": {stub: {"comments": [], "links": ["good"]}}},
           {k: v for k, v in good.items() if k != "issues"}, {**good, "issues": {card: str(uuid.UUID(int=1))}},
           {**good, "issues": {stub: "1"}}, {**good, "issues": []}]
    for i, value in ((0, "good"), (1, "comment"), (1, "author:0"), (2, "secret_pattern"), (3, "b")):
        texts = [list(t) for t in good["texts"]]
        texts[0][i] = value
        bad.append({**good, "texts": texts})
    for held in bad:
        write(held)
        with pytest.raises(cp.CheckpointError, match="invalid checkpoint"):
            cp.read(path)
    write(good, state="pending", digest=None)
    with pytest.raises(cp.CheckpointError):   # a certificate only beside the digest that binds it
        cp.read(path)
    # Only a witness with names may pass the old bound.
    many = {"codes": {SIZE: 60}, "texts": [[f"t_{n:08x}", "body", SIZE, digest] for n in range(60)], "waiting": {},
            "issues": {}}
    write(many)
    assert path.stat().st_size > cp.MAX_BYTES and cp.read(path)["withheld_texts"] == many
    path.write_text(json.dumps({**base, "scope": ["d" * 5000, "w", "t", "n"]}))
    with pytest.raises(cp.CheckpointError, match="size bound"):
        cp.read(path)


@pytest.fixture
def written(monkeypatch):
    """The keys of every witness written during the test."""
    seen, store = [], cp._store
    monkeypatch.setattr(cp, "_store", lambda path, obj: (seen.append(set(obj)), store(path, obj))[1])
    return seen


@pytest.mark.parametrize("value", [None, "false"])
def test_without_the_switch_a_refused_text_keeps_the_checkpoint_pending_in_the_old_format(
        unswitched, written, tmp_path, monkeypatch, value):
    _switch(value)
    _card("sent first", "plain")
    assert _sync()["exit"] == 0 and set(json.loads(_path().read_bytes())) == LEGACY_KEYS
    ids = _board()
    for _ in range(2):
        step = _sync(clean=False)
        assert step["exit"] == 3 and "checkpoint" not in step["stdout"] and "withheld_texts" not in step["stdout"], step
    boot = cli("linear-sync", "--checkpoint-bootstrap")
    assert boot["exit"] == 3 and "bootstrap refused: local changes, pause or conflicts remain" in boot["stdout"], boot
    assert set(json.loads(_path().read_bytes())) == LEGACY_KEYS and _witness()["state"] == "pending"
    with _cold(tmp_path, monkeypatch):
        refused("checkpoint is pending")
    # Clean again only when nothing is refused any more.
    assert _release(ids["good"], f"comment:{ids['keyed']}")["exit"] == 0
    _edit(ids["titled"], title="short enough")
    _edit(ids["bodied"], body="short enough")
    _sync(clean=False)
    with contextlib.closing(kb.connect()) as conn, kb.write_txn(conn):
        conn.execute("UPDATE task_comments SET body = 'short enough' WHERE id = ?", (ids["big"],))
    assert _sync()["exit"] == 0
    assert written == [LEGACY_KEYS] * 4                                          # pending and clean, twice each
    with _cold(tmp_path, monkeypatch, "blank2"):
        matched()


@pytest.mark.parametrize("field", ["body", "comment", "author"])
def test_without_the_switch_a_sent_text_that_would_be_refused_today_still_stops_the_checkpoint(
        unswitched, written, field):
    if field == "author":
        cfg = kb.kanban_home() / "config.yaml"
        cfg.write_text(cfg.read_text() + f'        comment_attribution: {{approved_ref: "{APPROVED}", team_id: {TEAM}, '
                                         f"namespace: {NS}}}\n")
    texts = {"body": "plain", "comment": "fine", "author": "lane-a", field: f"it is {OPAQUE}" if field != "author" else OPAQUE}
    card, other = _card("good", texts["body"]), _card("other", "plain")
    comment = _comment(card, texts["comment"], author=texts["author"])
    assert _sync()["exit"] == 0
    _vault(OPAQUE)
    _comment(other, "a later note")
    step = _sync(clean=False)
    why = {"body": f"card {card}: unsupported projection (egress:secret_pattern:body)",
           "comment": f"comment {comment}: unsupported projection (egress:secret_pattern:comment)",
           "author": f"comment {comment}: unsupported attribution"}[field]
    assert step["exit"] == 0 and f"checkpoint: unavailable: {why}" in step["stdout"], step
    assert written == [LEGACY_KEYS] * 3


def test_switched_off_again_the_next_sync_drops_the_names(fake, tmp_path, monkeypatch):
    _board()
    _sync()
    held = _witness()["withheld_texts"]
    with _cold(tmp_path, monkeypatch):                                          # reading the names needs no switch
        _switch()
        assert " withheld_texts=4 " in matched()["stdout"]
    _switch()
    _sync(clean=False)
    assert set(json.loads(_path().read_bytes())) == LEGACY_KEYS
    with _cold(tmp_path, monkeypatch, "blank2"):
        refused("checkpoint is pending")
    _switch("true")
    _sync()
    assert _witness()["withheld_texts"] == held


@pytest.mark.parametrize("value", ['"true"', "1", "null", "{texts: true}"])
@pytest.mark.parametrize("enrolled", [False, True])
def test_any_other_value_of_the_switch_is_refused_by_name(unswitched, value, enrolled):
    card = _card("good", "plain")
    if enrolled:
        _sync()
    _switch(value)
    want = "refused: kanban.linear.boards.default.withheld_texts must be a boolean"
    for step in (cli("linear-sync"), cli("linear-sync", "--rebuild"), *([cli("claim", card)] if enrolled else [])):
        assert step["exit"] and want in step["stdout"] + step["stderr"], step
    assert enrolled or not _path().exists()


# --- t_8d98a80b: a title up to Linear's own limit is sent like any other -------------------------------------------

def test_titles_up_to_linears_limit_sync_are_claimable_and_come_back_exactly(unswitched, tmp_path, monkeypatch):
    titles = {_card(t, "plain"): t for t in ("Vendor call notes " + "x" * (n - 18) for n in (201, 231, 512))}
    assert [len(t) for t in titles.values()] == [201, 231, 512]
    assert _sync()["exit"] == 0
    assert {c: unswitched.issues[_iid(unswitched, c)]["title"] for c in titles} == titles
    with contextlib.closing(kb.connect()) as conn:
        gate = lo.linear_gate(conn)
        assert [gate.claim_refusal(conn, c) for c in titles] == [None] * 3
    with _cold(tmp_path, monkeypatch):
        matched()
        assert {c: _show(c)["task"]["title"] for c in titles} == titles


def test_a_title_past_linears_limit_is_refused_with_no_write_request(unswitched):
    card = _card(BIG_TITLE, "plain")
    step = _sync(clean=False)
    assert step["exit"] == 3 and f"pending {card}: card {card}: {SIZE}:title" in step["stdout"], step
    assert not {"IssueCreate", "IssueUpdate", "CommentCreate", "AttachmentCreate"} & set(unswitched.ops())


def test_a_card_left_pending_by_the_old_cap_goes_out_with_its_comment_on_the_next_sync(unswitched, monkeypatch):
    with monkeypatch.context() as old:
        old.setattr(lt, "REAL_TEXT_MAX_TITLE", 200)
        card = _card("t" * 231, "plain")
        _comment(card, "waits for its card")
        assert f"pending {card}: card {card}: {SIZE}:title" in _sync(clean=False)["stdout"]
        assert not unswitched.issues and not unswitched.comments
    assert _sync()["exit"] == 0
    assert [i["title"] for i in unswitched.issues.values()] == ["t" * 231]
    assert [c["body"] for c in unswitched.comments.values()] == ["waits for its card"]


def test_a_title_linear_itself_refuses_keeps_only_its_own_card_pending(unswitched, monkeypatch):
    """Our cap set too high: the fake's own limit answers, for a new issue and for an edit of one it holds."""
    unswitched.atomic = True   # as live Linear: a refused alias undoes its batch
    monkeypatch.setattr(lt, "REAL_TEXT_MAX_TITLE", 600)
    edited = _card("first title", "plain")
    assert _sync()["exit"] == 0
    _edit(edited, title=BIG_TITLE)
    new, good = _card(BIG_TITLE, "plain"), _card("good", "plain")
    step = _sync(clean=False)
    assert step["exit"] == 3 and all(f"pending {c}: " in step["stdout"] for c in (edited, new)), step
    assert f"pending {good}" not in step["stdout"], step
    assert sorted(i["title"] for i in unswitched.issues.values()) == ["first title", "good"]
