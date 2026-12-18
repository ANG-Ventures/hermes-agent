"""Linear backend W7 (t_5b769463): a sent description is confirmed against the form Linear returned for OUR write.

Measured on the first real board (house-voice, 2026-12-18): 23 of 26 cards held ``readback_mismatch`` because Linear's
Markdown store rewrites real text (bare URL autolinked, brackets / underscores / a leading tilde escaped, a blank line
after a heading and under a line, list continuation lines re-indented). ``RewritingLinear`` applies exactly those
rewrites to every description it stores (and, for the comment tests, to every comment body), and answers each
mutation with the stored form, as Linear's ``issueCreate { issue { description } }`` does.

Offline: W1's recorded GraphQL fake; boards and text in ``tmp_path``; no network, no credentials.
"""
from __future__ import annotations

import contextlib
import re
import sys

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_linear_out as lo
from hermes_cli import kanban_linear_rebuild as rb
from tests.hermes_cli.test_kanban_linear_real_board import APPROVED, _board
from tests.hermes_cli.test_kanban_linear_transport import NS, PERSON, FakeLinear, _rid
from tests.hermes_cli.test_kanban_linear_w5 import _inject, cli

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="fcntl board sync lock")

REAL = f'{{approved_ref: "{APPROVED}"}}'
TITLE = "Vendor follow-up for Margot"
BODY = ("## Context\n"
        "Repo: ANG-Ventures/hermes-agent\n"
        "Status:\n"
        "Waiting on https://github.com/ANG-Ventures/hermes-agent/pull/1116 for the kanban_linear_out change.\n"
        "- first item [draft]\n"
        "    continued under the item\n"
        "~ about three cards")
COMMENT = "Called them; see https://example.com/ticket/42 about [draft] in kanban_linear_out."

_LINK = re.compile(r"\[(https?://[^\]\s]+)\]\(<\1>\)|(https?://[^\s<>()\[\]]+)")
_ITEM = re.compile(r"^\s*[-*+] ")


def _escape(seg: str) -> str:
    seg = re.sub(r"(?<!\\)([\[\]])", r"\\\1", seg)
    return re.sub(r"(?<=[A-Za-z0-9])_(?=\w)", r"\\_", seg)


def _line(line: str) -> str:
    out, at = [], 0
    for m in _LINK.finditer(line):
        out.append(_escape(line[at:m.start()]))
        url = m.group(1) or m.group(2)
        out.append(f"[{url}](<{url}>)")
        at = m.end()
    out.append(_escape(line[at:]))
    return re.sub(r"^(\s*)~", r"\1\\~", "".join(out))


def linear_markdown(text):
    """What Linear's Markdown store does to real text (the five shapes measured on house-voice). Idempotent."""
    if text is None:
        return None
    lines, out, in_item = text.split("\n"), [], False
    for i, raw in enumerate(lines):
        line = _line(raw)
        if _ITEM.match(line):
            in_item = True
        elif in_item and line[:1].isspace() and line.strip():
            line = "  " + line.lstrip()                      # a list continuation line, re-indented
        elif not line.strip() or not line[:1].isspace():
            in_item = False
        out.append(line)
        nxt = lines[i + 1] if i + 1 < len(lines) else ""
        if line.strip() and nxt.strip() and not _ITEM.match(nxt) and (
                line.lstrip().startswith("#") or line.rstrip().endswith(":")):
            out.append("")                                    # a blank line after a heading / under a line
    return "\n".join(out)


def test_the_fake_applies_every_measured_shape_and_is_idempotent():
    got = linear_markdown(BODY)
    assert got == ("## Context\n\n"
                   "Repo: ANG-Ventures/hermes-agent\n"
                   "Status:\n\n"
                   "Waiting on [https://github.com/ANG-Ventures/hermes-agent/pull/1116]"
                   "(<https://github.com/ANG-Ventures/hermes-agent/pull/1116>) for the kanban\\_linear\\_out change.\n"
                   "- first item \\[draft\\]\n"
                   "  continued under the item\n"
                   "\\~ about three cards"), got
    assert linear_markdown(got) == got
    assert lo.normalize(got) != lo.normalize(BODY)              # normalize does not model it, and is not grown to


class RewritingLinear(FakeLinear):
    """Linear storing Markdown: every description written (by us or by a person) is stored rewritten, and each
    mutation answers with the stored object. ``comments_too``: comment bodies are rewritten the same way.
    ``after_write``: called after a WriteBatch applied (a person acting between our send and our read-back)."""

    def __init__(self, comments_too: bool = False) -> None:
        super().__init__()
        self.comments_too = comments_too
        self.after_write = None
        self.fail_read = 0   # the next N ReadBatch requests raise (a read-back lost)

    def _IssueCreate(self, v):
        v = {**v, "input": {**v["input"], "description": linear_markdown(v["input"]["description"])}}
        return super()._IssueCreate(v)

    def _IssueUpdate(self, v):
        if "description" in v["input"]:
            v = {**v, "input": {**v["input"], "description": linear_markdown(v["input"]["description"])}}
        return super()._IssueUpdate(v)

    def _CommentCreate(self, v):
        if self.comments_too:
            v = {**v, "input": {**v["input"], "body": linear_markdown(v["input"]["body"])}}
        return super()._CommentCreate(v)

    def _AttachmentCreate(self, v):
        """Measured 2026-12-18: Linear also rewrites every attachment metadata value under a key named ``body``,
        at any depth, and no other key."""
        def walk(o):
            if isinstance(o, dict):
                return {k: linear_markdown(x) if k == "body" and isinstance(x, str) else walk(x) for k, x in o.items()}
            return [walk(x) for x in o] if isinstance(o, list) else o
        return super()._AttachmentCreate({**v, "input": {**v["input"], "metadata": walk(v["input"]["metadata"])}})

    def _ReadBatch(self, v):
        if self.fail_read:
            self.fail_read -= 1
            raise TimeoutError("synthetic lost read")
        return super()._ReadBatch(v)

    def _write_batch(self, query, v):
        reply = super()._write_batch(query, v)
        if self.after_write is not None:
            hook, self.after_write = self.after_write, None
            hook()
        return reply

    def person_edit(self, iid: str, **fields) -> None:
        if "description" in fields:
            fields["description"] = linear_markdown(fields["description"])
        super().person_edit(iid, **fields)


def _ops(fake, n: int = 0) -> list:
    return [op for op, _ in fake.requests[n:]]


def _setup(tmp_path, monkeypatch, fake, body=BODY):
    _inject(monkeypatch, fake)
    conn = _board(tmp_path, monkeypatch, real_text=REAL)
    card = kb.create_task(conn, title=TITLE, body=body)
    conn.close()
    return card


def _state(card):
    with contextlib.closing(kb.connect()) as conn:
        return lo.card_state(conn, card), _rid(conn, "card", card)


def test_create_confirms_against_the_returned_stored_form(tmp_path, monkeypatch, all_assignees_spawnable):
    fake = RewritingLinear()
    card = _setup(tmp_path, monkeypatch, fake)
    step = cli("linear-sync")
    assert step["exit"] == 0, step
    state, iid = _state(card)
    assert state == lo.CONFIRMED
    assert fake.issues[iid]["description"] == linear_markdown(BODY) != BODY     # Linear holds its own form
    with contextlib.closing(kb.connect()) as conn:
        assert kb.get_task(conn, card).body.endswith(BODY)                         # the local body is never rewritten
        assert conn.execute("SELECT COUNT(*) FROM kanban_linear_out_conflict").fetchone()[0] == 0


def test_the_record_keeps_the_exact_body_under_a_key_linear_does_not_rewrite(tmp_path, monkeypatch,
                                                                             all_assignees_spawnable):
    fake = RewritingLinear()
    card = _setup(tmp_path, monkeypatch, fake)
    assert cli("linear-sync")["exit"] == 0
    state, iid = _state(card)
    record = next(iter(fake.issues[iid]["attachments"].values()))["metadata"]["card"]
    assert state == lo.CONFIRMED and "body" not in record and record["src"] == BODY, record


def test_an_agent_edit_that_drops_the_origin_header_is_sent_not_held(tmp_path, monkeypatch, all_assignees_spawnable):
    """Measured on sandbox KAN 2026-12-18: `kanban edit --body` replaces the whole body, origin header included; the
    read-back (header put back from the local body: none now) then differed from the confirmed baseline (header
    included) and the card was held as a person's edit that nobody made."""
    fake = RewritingLinear()
    card = _setup(tmp_path, monkeypatch, fake)
    assert cli("linear-sync")["exit"] == 0
    new = BODY.replace("Waiting on", "Still waiting on")
    with contextlib.closing(kb.connect()) as conn:
        assert kb.get_task(conn, card).body != BODY            # the created card carries the header
        kb.edit_task(conn, card, body=new)                      # ... and this edit drops it
    step = cli("linear-sync")
    state, iid = _state(card)
    assert step["exit"] == 0 and state == lo.CONFIRMED, step
    assert fake.issues[iid]["description"] == linear_markdown(new)


def test_a_person_line_starting_with_origin_is_text_and_holds(tmp_path, monkeypatch, all_assignees_spawnable):
    """Only the card's own local header is taken off before hashing: a line a person writes in Linear that begins
    ``origin:`` is content, and a pending local edit must not overwrite it."""
    fake = RewritingLinear()
    card = _setup(tmp_path, monkeypatch, fake)
    assert cli("linear-sync")["exit"] == 0
    with contextlib.closing(kb.connect()) as conn:
        kb.edit_task(conn, card, body=BODY)                     # the header is gone locally; same text
    assert cli("linear-sync")["exit"] == 0
    state, iid = _state(card)
    assert state == lo.CONFIRMED
    person = "origin: written in Linear\n\n" + fake.issues[iid]["description"]
    fake.person_edit(iid, description=person)
    with contextlib.closing(kb.connect()) as conn:
        kb.edit_task(conn, card, body="Local replacement")
    cli("linear-sync")
    assert _state(card)[0] == lo.CONFLICT
    assert fake.issues[iid]["description"].startswith("origin: written in Linear")   # never overwritten


def test_update_confirms_and_a_no_change_sync_sends_nothing(tmp_path, monkeypatch, all_assignees_spawnable):
    fake = RewritingLinear()
    card = _setup(tmp_path, monkeypatch, fake)
    assert cli("linear-sync")["exit"] == 0
    with contextlib.closing(kb.connect()) as conn:   # an edit that keeps the card's origin header (never sent)
        new = kb.get_task(conn, card).body + "\n## Next\nAsk about https://example.com/a_b and [x]."
        kb.edit_task(conn, card, body=new)
    new = new[new.index(BODY):]
    n = len(fake.requests)
    step = cli("linear-sync")
    assert step["exit"] == 0, step
    upd = [v for op, v in fake.requests[n:] if op == "IssueUpdate"]
    assert [u["input"]["description"] for u in upd] == [new]                 # the description was sent once
    state, iid = _state(card)
    assert state == lo.CONFIRMED and fake.issues[iid]["description"] == linear_markdown(new)
    n = len(fake.requests)
    assert cli("linear-sync")["exit"] == 0                                    # nothing pending: nothing sent
    assert not set(_ops(fake, n)) & {"IssueCreate", "IssueUpdate", "CommentCreate", "AttachmentCreate"}


def test_a_lost_read_back_is_confirmed_next_time_with_no_send(tmp_path, monkeypatch, all_assignees_spawnable):
    """Property 4: the write landed and its reply carried the stored form, the read-back was lost. The next sync's
    pre-read equals that stored form and the local text is the one sent: confirmed, nothing sent again."""
    fake = RewritingLinear()
    card = _setup(tmp_path, monkeypatch, fake)
    fake.after_write = lambda: setattr(fake, "fail_read", 1)
    assert cli("linear-sync")["exit"] == 3
    assert _state(card)[0] == lo.PENDING
    n = len(fake.requests)
    assert cli("linear-sync")["exit"] == 0
    assert _state(card)[0] == lo.CONFIRMED
    assert not set(_ops(fake, n)) & {"IssueCreate", "IssueUpdate", "AttachmentCreate"}, _ops(fake, n)


def test_a_person_edit_between_our_send_and_the_read_back_holds(tmp_path, monkeypatch, all_assignees_spawnable):
    fake = RewritingLinear()
    card = _setup(tmp_path, monkeypatch, fake)
    fake.after_write = lambda: fake.person_edit(next(iter(fake.issues)), description="A person's own text, see #12")
    step = cli("linear-sync")
    assert step["exit"] == 3, step
    state, iid = _state(card)
    assert state == lo.CONFLICT
    with contextlib.closing(kb.connect()) as conn:
        (reason,) = conn.execute("SELECT reason FROM kanban_linear_out_conflict WHERE key = ?", (card,)).fetchone()
        assert reason == "readback_mismatch"
        assert kb.get_task(conn, card).body.endswith(BODY)                          # both texts kept: ours locally ...
        assert lo.Gate(None).claim_refusal(conn, card) == lo.REFUSE_CONFLICT  # ... and never claimable
    assert fake.issues[iid]["description"] == linear_markdown("A person's own text, see #12")   # ... theirs in Linear


def test_a_person_edit_with_a_status_only_send_is_held_not_taken_as_ours(tmp_path, monkeypatch,
                                                                          all_assignees_spawnable):
    """Stop line: an update that carries no description returns whatever Linear holds (here a person's text); it is
    never recorded as the stored form of our write."""
    fake = RewritingLinear()
    card = _setup(tmp_path, monkeypatch, fake)
    assert cli("linear-sync")["exit"] == 0
    _, iid = _state(card)
    with contextlib.closing(kb.connect()) as conn:
        kb.archive_task(conn, card)
    fake.after_write = None
    fake.person_edit(iid, description="Person text [v2] at https://example.com/x_y")
    # the poll sees the person's edit first and imports it; switch the poll off to reach the outbound decision alone
    from hermes_cli import kanban_linear_in as li
    monkeypatch.setattr(li, "poll", lambda *a, **k: li.PollReport())
    step = cli("linear-sync")
    assert step["exit"] == 3, step
    assert _state(card)[0] == lo.CONFLICT
    with contextlib.closing(kb.connect()) as conn:
        (reason,) = conn.execute("SELECT reason FROM kanban_linear_out_conflict WHERE key = ?", (card,)).fetchone()
        assert reason.startswith("person_edit") and "body" in reason, reason
        assert kb.get_task(conn, card).body.endswith(BODY)


def test_a_later_person_edit_is_imported_as_linear_returns_it_and_becomes_the_baseline(
        tmp_path, monkeypatch, all_assignees_spawnable):
    fake = RewritingLinear()
    card = _setup(tmp_path, monkeypatch, fake)
    assert cli("linear-sync")["exit"] == 0
    _, iid = _state(card)
    fake.person_edit(iid, description="Person text [v2] at https://example.com/x_y")
    assert cli("linear-sync")["exit"] == 0
    stored = linear_markdown("Person text [v2] at https://example.com/x_y")
    with contextlib.closing(kb.connect()) as conn:
        assert kb.get_task(conn, card).body.endswith(stored)                  # named limit: escapes come in
        assert lo.card_state(conn, card) == lo.CONFIRMED
        kb.archive_task(conn, card)                                           # an outbound send after the import
    n = len(fake.requests)
    assert cli("linear-sync")["exit"] == 0
    assert _state(card)[0] == lo.CONFIRMED                                     # no false person_edit hold
    upd = [v["input"] for op, v in fake.requests[n:] if op == "IssueUpdate"]
    assert upd and all("description" not in u for u in upd), upd             # the imported text is not sent back
    assert fake.issues[iid]["description"] == stored


def test_unenrol_then_re_enrol_confirms_with_no_second_issue(tmp_path, monkeypatch, all_assignees_spawnable):
    fake = RewritingLinear()
    card = _setup(tmp_path, monkeypatch, fake)
    assert cli("linear-sync")["exit"] == 0
    with contextlib.closing(kb.connect()) as conn:
        rb.unenrol(conn)
        lo.enroll(conn, NS, board="default")
        assert lo.card_state(conn, card) == lo.PENDING                         # a fresh snapshot: pending again
    n = len(fake.requests)
    step = cli("linear-sync")
    assert step["exit"] == 0, step
    assert _state(card)[0] == lo.CONFIRMED and len(fake.issues) == 1
    assert not set(_ops(fake, n)) & {"IssueCreate", "IssueUpdate"}, _ops(fake, n)


@pytest.mark.parametrize("comments_too", [False, True])
def test_a_comment_with_a_url_brackets_and_an_identifier_confirms(tmp_path, monkeypatch, all_assignees_spawnable,
                                                                    comments_too):
    fake = RewritingLinear(comments_too=comments_too)
    card = _setup(tmp_path, monkeypatch, fake)
    with contextlib.closing(kb.connect()) as conn:
        kb.add_comment(conn, card, "lane-a", COMMENT)
    step = cli("linear-sync")
    assert step["exit"] == 0, step
    assert _state(card)[0] == lo.CONFIRMED
    (stored,) = [c["body"] for c in fake.comments.values()]
    assert stored == (linear_markdown(COMMENT) if comments_too else COMMENT)
    n = len(fake.requests)
    assert cli("linear-sync")["exit"] == 0
    assert "CommentCreate" not in _ops(fake, n)


@pytest.mark.parametrize("fake_kind", ["plain", "rewriting"])
def test_a_batch_of_25_rewritten_bodies_confirms_in_the_same_requests_as_unrewritten_text(
        tmp_path, monkeypatch, all_assignees_spawnable, fake_kind):
    """25 cards, each body rewritten by Linear: one read, one mutation, one read-back, as for text Linear keeps."""
    fake = FakeLinear() if fake_kind == "plain" else RewritingLinear()
    _inject(monkeypatch, fake)
    conn = _board(tmp_path, monkeypatch, real_text=REAL)
    cards = [kb.create_task(conn, title=f"{TITLE} {i}", body=f"{BODY}\nCard {i}: see https://example.com/c_{i}")
             for i in range(25)]
    conn.close()
    step = cli("linear-sync")
    assert step["exit"] == 0, step
    with contextlib.closing(kb.connect()) as conn:
        assert {lo.card_state(conn, c) for c in cards} == {lo.CONFIRMED}
    if fake_kind == "rewriting":
        assert all(i["description"] != BODY and "\\[draft\\]" in i["description"] for i in fake.issues.values())
    print(f"{fake_kind}: {len(fake.http)} requests {fake.http}")
    assert fake.http == ["Viewer", "Issues", "ReadBatch", "WriteBatch", "ReadBatch"], fake.http


def test_a_person_edit_normalize_cannot_see_is_imported_not_taken_as_ours(tmp_path, monkeypatch,
                                                                         all_assignees_spawnable):
    """Prism aad439d0d8cd: the stored side is compared byte for byte. A person's edit that ``normalize`` folds away
    (``+ `` to ``- `` inside a fenced diff) on a card whose URL Linear rewrote is imported, never read as ours."""
    body = "See https://example.com/x\n\n```diff\n+ enable backups\n```"
    fake = RewritingLinear()
    card = _setup(tmp_path, monkeypatch, fake, body=body)
    assert cli("linear-sync")["exit"] == 0
    _, iid = _state(card)
    edited = body.replace("+ enable", "- enable")
    assert lo.normalize(linear_markdown(edited)) == lo.normalize(linear_markdown(body))   # normalize cannot tell
    fake.person_edit(iid, description=edited)
    assert cli("linear-sync")["exit"] == 0
    with contextlib.closing(kb.connect()) as conn:
        got = kb.get_task(conn, card).body
    assert got.endswith(linear_markdown(edited)) and "+ enable" not in got, got


def test_a_local_edit_normalize_cannot_see_is_not_confirmed_by_the_old_stored_row(tmp_path, monkeypatch,
                                                                                   all_assignees_spawnable):
    """Prism c732ee8aa502: the sent side of a card row is exact too. A local ``+ `` to ``- `` edit inside a fenced
    diff, with Linear still holding its form of the ORIGINAL write, is not our write of the edited text."""
    from hermes_cli import kanban_linear_transport as lt
    from tests.hermes_cli.test_kanban_linear_transport import ORG, TEAM
    body = "See https://example.com/x\n\n```diff\n+ enable backups\n```"
    fake = RewritingLinear()
    card = _setup(tmp_path, monkeypatch, fake, body=body)
    assert cli("linear-sync")["exit"] == 0
    _, iid = _state(card)
    stored = fake.issues[iid]["description"]
    assert stored == linear_markdown(body) != body
    edited = body.replace("+ enable", "- enable")
    assert lo.normalize(edited) == lo.normalize(body)                       # normalize cannot tell
    with contextlib.closing(kb.connect()) as conn:
        tr = lt.LinearTransport(conn, TEAM, NS, lambda: "token-synthetic", ORG, post=fake.post, sleep=lambda s: None)
        sent = conn.execute("SELECT COUNT(*) FROM kanban_linear_out_stored WHERE linear_id = ?", (iid,)).fetchone()
        assert sent[0] == 1
        assert tr._ours("card", iid, stored, body)                           # our write, in Linear's form
        assert not tr._ours("card", iid, stored, edited)                     # not our write of the edited text
