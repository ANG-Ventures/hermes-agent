"""Linear backend H1 (t_591fb8a9): the local ``origin:`` header is out of every guarded-body comparison, and (Apollo's
cut, 2026-12-18) a Linear description whose first non-empty line begins ``origin:`` is an unsupported record: never
imported, never applied by a release, the card held ``origin_line_in_linear``. Property 4 (folded in from t_60dc492e): whether a
local title or description differs from the confirmed one is decided on the exact text.

Measured on sandbox team KAN 2026-12-18 (md_card2.out): a kernel-created card carries an ``origin:`` first line;
``kanban edit --body`` replaced the whole body, header included, and the next flush held the card ``person_edit``
for an edit nobody made. md_card3.out: a local ``+ enable backups`` to ``- enable backups`` edit inside a fenced diff
read confirmed with no send and Linear kept the old line.

All on W7's Markdown-rewriting fake (the real transport over recorded GraphQL; no network, no credentials).
"""
from __future__ import annotations

import contextlib
import json
import sys

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_linear_out as lo
from hermes_cli import kanban_linear_transport as lt
from tests.hermes_cli.test_kanban_linear_w5 import cli
from tests.hermes_cli.test_kanban_linear_w7 import BODY, RewritingLinear, _setup, _state, linear_markdown

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="fcntl board sync lock")

WRITES = {"IssueCreate", "IssueUpdate", "CommentCreate", "AttachmentCreate", "WriteBatch"}


def _sync(fake, n=None) -> tuple[int, list]:
    """One ``linear-sync``: its exit code and every description sent since request ``n`` (default: this sync), one
    entry per create/update carrying one. A verb flushes inline, so pass the mark taken before it."""
    n = len(fake.requests) if n is None else n
    rc = cli("linear-sync")["exit"]
    return rc, [v["input"]["description"] for op, v in fake.requests[n:]
                if op in ("IssueCreate", "IssueUpdate") and "description" in v["input"]]


def _writes(fake, n: int) -> set:
    return {op for op, _ in fake.requests[n:]} & WRITES


def _body(card: str) -> str:
    with contextlib.closing(kb.connect()) as conn:
        return kb.get_task(conn, card).body


def _edit(fake, card: str, body: str) -> int:
    """``kanban edit --body`` (it flushes inline); the request mark taken before it."""
    n = len(fake.requests)
    assert cli("edit", card, "--body", body)["exit"] in (0, 3)
    return n


def _header(card: str) -> str:
    body = _body(card)
    assert body.startswith("origin:") and body.endswith(BODY), body      # the kernel stamped it at create
    return body[:len(body) - len(BODY)]


def _synced(tmp_path, monkeypatch, body=BODY):
    fake = RewritingLinear()
    card = _setup(tmp_path, monkeypatch, fake, body=body)
    assert _sync(fake)[0] == 0
    state, iid = _state(card)
    assert state == lo.CONFIRMED
    return fake, card, iid


def _unstamped(tmp_path, monkeypatch, text: str):
    """A synced card whose local body is ``text`` with no header (the header dropped and confirmed)."""
    fake, card, iid = _synced(tmp_path, monkeypatch)
    mark = _edit(fake, card, text)
    assert _sync(fake, mark)[0] == 0 and _state(card)[0] == lo.CONFIRMED and _body(card) == text
    return fake, card, iid


# --- property 1: the header is not text ------------------------------------------------------------------------

def test_a_whole_body_edit_dropping_only_the_header_sends_nothing_and_stays_confirmed(
        tmp_path, monkeypatch, all_assignees_spawnable):
    fake, card, iid = _synced(tmp_path, monkeypatch)
    _header(card)
    n = _edit(fake, card, BODY)                     # kanban edit --body: the header is gone, the text the same
    rc, sent = _sync(fake, n)
    assert (rc, sent, _state(card)[0]) == (0, [], lo.CONFIRMED)
    assert not {"IssueUpdate", "IssueCreate"} & _writes(fake, n)
    assert fake.issues[iid]["description"] == linear_markdown(BODY)
    with contextlib.closing(kb.connect()) as conn:
        assert conn.execute("SELECT COUNT(*) FROM kanban_linear_out_conflict").fetchone()[0] == 0


def test_measured_md_card2_a_whole_body_edit_dropping_the_header_is_sent_and_confirmed_never_held(
        tmp_path, monkeypatch, all_assignees_spawnable):
    fake, card, iid = _synced(tmp_path, monkeypatch)
    new = BODY.replace("Waiting on", "Still waiting on")
    mark = _edit(fake, card, new)
    rc, sent = _sync(fake, mark)
    assert (rc, sent, _state(card)[0]) == (0, [new], lo.CONFIRMED)
    assert fake.issues[iid]["description"] == linear_markdown(new)


@pytest.mark.parametrize("change_text", [False, True])
def test_keeping_or_restamping_the_header(tmp_path, monkeypatch, all_assignees_spawnable, change_text):
    fake, card, iid = _synced(tmp_path, monkeypatch)
    header = _header(card)
    text = BODY + "\nOne more line." if change_text else BODY
    for head in (header, "origin: cli restamp · session s-2 · 2026-12-18\n\n"):   # keeps, then restamps
        mark = _edit(fake, card, head + text)
        rc, sent = _sync(fake, mark)
        assert rc == 0 and _state(card)[0] == lo.CONFIRMED
        assert sent == ([text] if change_text and head == header else []), sent   # the header never goes out
    assert fake.issues[iid]["description"] == linear_markdown(text)


def test_a_restamped_header_alone_is_not_judged_by_egress(tmp_path, monkeypatch, all_assignees_spawnable):
    """The text Linear holds is the confirmed one: a header-only change judges and sends no text (on any board)."""
    fake, card, iid = _synced(tmp_path, monkeypatch)
    judged = []
    real = lt.egress_refusal

    def spy(rev, **kw):
        judged.append(kw.get("texts", True))
        return real(rev, **kw)
    monkeypatch.setattr(lt, "egress_refusal", spy)
    mark = _edit(fake, card, "origin: cli restamp · session s-3 · 2026-12-18\n\n" + BODY)
    assert _sync(fake, mark)[:2] == (0, []) and _state(card)[0] == lo.CONFIRMED
    assert judged and not any(judged), judged


# --- property 2, by Apollo's cut: a Linear description led by ``origin:`` is an unsupported record -----------------

def _reason(card: str):
    with contextlib.closing(kb.connect()) as conn:
        row = conn.execute("SELECT reason FROM kanban_linear_out_conflict WHERE key = ?", (card,)).fetchone()
    return row and row[0]


def _no_header_bytes(fake, header: str) -> None:
    """Stop line: no request ever carried the local header's line."""
    line = header.strip()
    assert line and not any(line in json.dumps(v) for _, v in fake.requests), line


def _release(card: str, stands: str) -> dict:
    lt._MEMO.clear()
    return cli("linear-release", card, "--stands", stands)


def _refused_person(card: str) -> None:
    step = _release(card, "person")
    assert step["exit"] == 2 and lo.REFUSE_ORIGIN_LINE in step["stderr"], step
    assert _state(card)[0] == lo.CONFLICT and _reason(card) == lo.ORIGIN_LINE


def test_prism_6cbc5ec329a2_a_person_origin_line_over_an_unstamped_body_holds(
        tmp_path, monkeypatch, all_assignees_spawnable):
    fake, card, iid = _unstamped(tmp_path, monkeypatch, "Baseline")
    person = "origin: written in Linear\n\nBaseline"
    fake.person_edit(iid, description=person)
    mark = _edit(fake, card, "Local replacement")
    rc, sent = _sync(fake, mark)
    assert (rc, sent, _state(card)[0], _reason(card)) == (3, [], lo.CONFLICT, lo.ORIGIN_LINE)
    assert fake.issues[iid]["description"] == linear_markdown(person)          # never overwritten
    assert _body(card) == "Local replacement"


def test_a_person_origin_line_over_a_stamped_body_holds(tmp_path, monkeypatch, all_assignees_spawnable):
    fake, card, iid = _synced(tmp_path, monkeypatch)
    header = _header(card)
    person = "origin: written in Linear\n\n" + fake.issues[iid]["description"]
    fake.person_edit(iid, description=person)
    mark = _edit(fake, card, header + BODY + "\nAn agent line.")
    rc, sent = _sync(fake, mark)
    assert (rc, sent, _state(card)[0], _reason(card)) == (3, [], lo.CONFLICT, lo.ORIGIN_LINE)
    assert fake.issues[iid]["description"] == linear_markdown(person)
    _no_header_bytes(fake, header)


def test_prism_0388b5574a29_release_person_over_an_origin_line_is_refused_agent_sends_the_local_text(
        tmp_path, monkeypatch, all_assignees_spawnable):
    fake, card, iid = _unstamped(tmp_path, monkeypatch, BODY)
    person = "origin: vendor notes\n\nPlan A"
    fake.person_edit(iid, description=person)
    mark = _edit(fake, card, "Plan B")
    assert _sync(fake, mark)[0] == 3 and _reason(card) == lo.ORIGIN_LINE
    n = len(fake.requests)
    _refused_person(card)
    assert not {"IssueUpdate", "IssueCreate"} & _writes(fake, n), fake.requests[n:]
    assert fake.issues[iid]["description"] == linear_markdown(person) and _body(card) == "Plan B"
    n = len(fake.requests)
    assert _release(card, "agent")["exit"] == 0                                   # explicit: the agent's text stands
    rc, sent = _sync(fake, n)
    assert (rc, sent, _state(card)[0]) == (0, ["Plan B"], lo.CONFIRMED)
    assert fake.issues[iid]["description"] == linear_markdown("Plan B")


@pytest.mark.parametrize("stamped", [False, True])
def test_an_origin_led_linear_text_is_never_imported_and_holds(tmp_path, monkeypatch, all_assignees_spawnable,
                                                               stamped):
    fake, card, iid = (_synced if stamped else _unstamped)(tmp_path, monkeypatch, *(() if stamped else (BODY,)))
    header = _header(card) if stamped else ""
    person = "origin: vendor notes\n\nPlan A"
    fake.person_edit(iid, description=person)
    assert _sync(fake)[0] == 3                                                  # not imported: held
    assert _body(card) == header + BODY and _reason(card) == lo.ORIGIN_LINE
    with contextlib.closing(kb.connect()) as conn:
        kb.archive_task(conn, card)                                            # a status-only change
    rc, sent = _sync(fake)
    assert (rc, sent, _state(card)[0]) == (3, [], lo.CONFLICT)                 # nothing sent over it
    assert fake.issues[iid]["description"] == linear_markdown(person)
    _refused_person(card)
    if stamped:
        _no_header_bytes(fake, header)


def test_prism_e72a4694ad08_a_linear_text_led_by_the_stamp_line_holds_and_never_sends_the_stamp(
        tmp_path, monkeypatch, all_assignees_spawnable):
    fake, card, iid = _synced(tmp_path, monkeypatch)
    header = _header(card)
    person = header.strip() + "\nedited"
    fake.person_edit(iid, description=person)
    assert _sync(fake)[0] == 3 and _reason(card) == lo.ORIGIN_LINE              # not imported
    assert _body(card) == header + BODY
    n = len(fake.requests)
    with contextlib.closing(kb.connect()) as conn:
        kb.archive_task(conn, card)                                            # a status-only change
    rc, sent = _sync(fake)
    assert (rc, sent, _state(card)[0]) == (3, [], lo.CONFLICT)
    assert not {"IssueUpdate", "IssueCreate"} & _writes(fake, n)
    assert fake.issues[iid]["description"] == linear_markdown(person)
    _refused_person(card)


def test_prism_ad147e0596ec_release_agent_over_an_origin_line_sends_the_local_text_whole(
        tmp_path, monkeypatch, all_assignees_spawnable):
    fake, card, iid = _unstamped(tmp_path, monkeypatch, "Original")
    fake.person_edit(iid, description="origin: notes\n\nOriginal")
    assert _sync(fake)[0] == 3 and _body(card) == "Original"                     # not imported
    fake.person_edit(iid, description="Other")
    mark = _edit(fake, card, "Draft")
    assert _sync(fake, mark)[0] == 3 and _state(card)[0] == lo.CONFLICT
    n = len(fake.requests)
    assert _release(card, "agent")["exit"] == 0
    rc, sent = _sync(fake, n)
    assert (rc, sent, _state(card)[0]) == (0, ["Draft"], lo.CONFIRMED)
    assert fake.issues[iid]["description"] == linear_markdown("Draft")


class FailingWriteLinear(RewritingLinear):
    """The next ``fail_write`` write batches raise before anything is applied (a mutation that never lands)."""

    def __init__(self) -> None:
        super().__init__()
        self.fail_write = 0

    def _write_batch(self, query, v):
        if self.fail_write:
            self.fail_write -= 1
            raise TimeoutError("synthetic write lost before it applied")
        return super()._write_batch(query, v)


def _released(card: str) -> bool:
    with contextlib.closing(kb.connect()) as conn:
        return lo.agent_released(conn, card)


def test_prism_0a937f270dc3_a_failed_send_never_lets_a_person_origin_line_read_as_our_header(
        tmp_path, monkeypatch, all_assignees_spawnable):
    """Ruling 2 B: no recorded header. Only the card's CURRENT local header comes off a read, so the header of a send
    that never landed cannot make a person's origin: line look like our own write."""
    fake = FailingWriteLinear()
    card = _setup(tmp_path, monkeypatch, fake)
    assert _sync(fake)[0] == 0
    mark = _edit(fake, card, "Original")
    assert _sync(fake, mark)[0] == 0 and _state(card)[0] == lo.CONFIRMED
    iid = _state(card)[1]
    fake.fail_write = 1
    _edit(fake, card, "origin: draft\n\nPlan B")               # header + "Plan B"; the write never applies
    assert fake.issues[iid]["description"] == linear_markdown("Original") and _state(card)[0] == lo.PENDING
    person = "origin: draft\n\nPlan B"
    fake.person_edit(iid, description=person)
    mark = _edit(fake, card, "Plan C")
    rc, sent = _sync(fake, mark)
    assert (rc, sent, _state(card)[0], _reason(card)) == (3, [], lo.CONFLICT, lo.ORIGIN_LINE)
    assert fake.issues[iid]["description"] == linear_markdown(person)          # never overwritten
    _refused_person(card)


def test_prism_901bfd2d7293_an_origin_line_under_the_header_is_refused_before_any_request(
        tmp_path, monkeypatch, all_assignees_spawnable):
    """Ruling 2 A: a local text part led by origin: never leaves, so Linear never holds one by our hand."""
    fake, card, iid = _synced(tmp_path, monkeypatch)
    header = _header(card)
    n = len(fake.requests)
    step = cli("edit", card, "--body", header + "origin: vendor notes\n\nPlan A")
    assert step["exit"] in (0, 3)
    rc, sent = _sync(fake, n)
    assert (rc, sent, _state(card)[0]) == (3, [], lo.PENDING)
    assert not {"IssueUpdate", "IssueCreate"} & _writes(fake, n), fake.requests[n:]
    out = cli("linear-sync")
    assert lo.ORIGIN_LINE_EGRESS in out["stdout"] + out["stderr"], out
    assert fake.issues[iid]["description"] == linear_markdown(BODY)
    assert lo.REFUSE_PENDING in cli("claim", card)["stderr"] + cli("claim", card)["stdout"]   # unclaimable
    assert lt.egress_refusal(lo.Revision("card", card, 0, "x", {"state": {
        "title": "t", "body": header + "origin: vendor notes\n\nPlan A", "status": "todo"}}), real_text=True
        ).endswith(lo.ORIGIN_LINE_EGRESS)                                      # the dry-run decision says the same
    mark = _edit(fake, card, header + "Vendor notes\n\nPlan A")               # the agent changes that line
    rc, sent = _sync(fake, mark)
    assert (rc, sent, _state(card)[0]) == (0, ["Vendor notes\n\nPlan A"], lo.CONFIRMED)


def test_release_agent_over_an_origin_line_is_its_own_mark_spent_by_the_confirm(
        tmp_path, monkeypatch, all_assignees_spawnable):
    """Ruling 2 A: --stands agent is authorised by the release itself (one row), never by a confirmed hash. Its write
    is lost here, so a full sync runs after it: inbound neither imports nor re-holds, the flush sends the local text
    once and the confirm clears the mark; the same line written again is held again."""
    fake = FailingWriteLinear()
    card = _setup(tmp_path, monkeypatch, fake)
    assert _sync(fake)[0] == 0
    mark = _edit(fake, card, BODY)
    assert _sync(fake, mark)[0] == 0 and _state(card)[0] == lo.CONFIRMED
    iid = _state(card)[1]
    person = "origin: vendor notes\n\nPlan A"
    fake.person_edit(iid, description=person)
    assert _sync(fake)[0] == 3 and _reason(card) == lo.ORIGIN_LINE and not _released(card)
    fake.fail_write = 1                                                       # the release's own flush never lands
    assert _release(card, "agent")["exit"] == 0 and _released(card)
    assert fake.issues[iid]["description"] == linear_markdown(person)
    n = len(fake.requests)
    rc, sent = _sync(fake, n)
    assert (rc, sent, _state(card)[0]) == (0, [BODY], lo.CONFIRMED) and not _released(card)
    assert fake.issues[iid]["description"] == linear_markdown(BODY) and _body(card) == BODY
    fake.person_edit(iid, description=person)                                  # the same line again: held again
    assert _sync(fake)[0] == 3 and _reason(card) == lo.ORIGIN_LINE and _body(card) == BODY


def test_a_status_only_sync_on_a_stamped_card_sends_no_header_bytes(tmp_path, monkeypatch, all_assignees_spawnable):
    fake, card, iid = _synced(tmp_path, monkeypatch)
    header = _header(card)
    with contextlib.closing(kb.connect()) as conn:
        kb.archive_task(conn, card)
    rc, sent = _sync(fake)
    assert (rc, sent, _state(card)[0]) == (0, [], lo.CONFIRMED)
    assert fake.issues[iid]["description"] == linear_markdown(BODY)
    _no_header_bytes(fake, header)


# --- property 3: release on a stamped card needs no body send ----------------------------------------------------

def test_prism_8ca12e96b145_release_person_on_a_stamped_card_confirms_with_no_body_egress(
        tmp_path, monkeypatch, all_assignees_spawnable):
    """The person's text would fail egress (a secret pattern) if it were sent; it is not sent, so it confirms."""
    fake, card, iid = _synced(tmp_path, monkeypatch)
    header = _header(card)
    person = "Person note with token ghp_" + "a1B2" * 9
    assert lt.egress_refusal(lo.Revision("card", card, 0, "x", {"state": {
        "title": "t", "body": person, "status": "todo"}}), real_text=True)       # it would be refused
    fake.person_edit(iid, description=person)
    assert cli("edit", card, "--title", "bravo card")["exit"] == 0              # the body itself is untouched
    assert _sync(fake)[0] == 3 and _state(card)[0] == lo.CONFLICT
    n = len(fake.requests)
    lt._MEMO.clear()
    step = cli("linear-release", card, "--stands", "person")
    assert step["exit"] == 0 and "flush: confirmed" in step["stdout"], step
    assert not {"IssueUpdate", "IssueCreate"} & _writes(fake, n)
    assert _body(card) == header + linear_markdown(person) and _state(card)[0] == lo.CONFIRMED


# --- property 4: exact text ----------------------------------------------------------------------------------------

def test_measured_md_card3_a_fenced_diff_sign_flip_is_sent(tmp_path, monkeypatch, all_assignees_spawnable):
    body = "See https://example.com/x\n\n```diff\n+ enable backups\n```"
    fake, card, iid = _synced(tmp_path, monkeypatch, body=body)
    header = _body(card)[:-len(body)]
    edited = body.replace("+ enable", "- enable")
    assert lo.normalize(edited) == lo.normalize(body)                           # normalize cannot tell them apart
    mark = _edit(fake, card, header + edited)
    rc, sent = _sync(fake, mark)
    assert (rc, sent, _state(card)[0]) == (0, [edited], lo.CONFIRMED)
    assert fake.issues[iid]["description"] == linear_markdown(edited) and "- enable backups" in edited
    n = len(fake.requests)
    assert _sync(fake)[:2] == (0, []) and not _writes(fake, n)


class TrimmingLinear(RewritingLinear):
    """Linear also drops trailing blank lines from a stored description (answered as the stored form)."""

    def _IssueUpdate(self, v):
        if isinstance(v["input"].get("description"), str):
            v = {**v, "input": {**v["input"], "description": v["input"]["description"].rstrip("\n")}}
        return super()._IssueUpdate(v)


def test_a_trailing_blank_only_edit_is_sent_once_then_a_no_change_sync_sends_nothing(
        tmp_path, monkeypatch, all_assignees_spawnable):
    fake = TrimmingLinear()
    card = _setup(tmp_path, monkeypatch, fake)
    assert _sync(fake)[0] == 0
    mark = _edit(fake, card, _body(card) + "\n\n")
    rc, sent = _sync(fake, mark)
    state, iid = _state(card)
    assert (rc, sent, state) == (0, [BODY + "\n\n"], lo.CONFIRMED)
    assert fake.issues[iid]["description"] == linear_markdown(BODY)             # Linear's own form of our write
    n = len(fake.requests)
    assert _sync(fake)[:2] == (0, []) and not _writes(fake, n)



def test_a_person_sign_flip_in_text_linear_keeps_as_sent_holds_a_pending_local_edit(
        tmp_path, monkeypatch, all_assignees_spawnable):
    """Stop line, property 4 on the read side: Linear keeps this body as sent (no rewrite, no stored row needed), a
    person flips ``+ `` to ``- `` in it, and a pending local edit of the same body is held, never sent over it."""
    body = "```diff\n+ enable backups\n```"
    fake, card, iid = _synced(tmp_path, monkeypatch, body=body)
    header = _body(card)[:-len(body)]
    assert fake.issues[iid]["description"] == body
    fake.person_edit(iid, description=body.replace("+ enable", "- enable"))
    mark = _edit(fake, card, header + body + "\nagent line")
    rc, sent = _sync(fake, mark)
    assert (rc, sent, _state(card)[0]) == (3, [], lo.CONFLICT)
    assert fake.issues[iid]["description"] == body.replace("+ enable", "- enable")
