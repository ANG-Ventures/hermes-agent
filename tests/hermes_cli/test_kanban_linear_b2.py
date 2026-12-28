"""Linear backend B2 (t_56f7f4bd): a board can defer its sends to the sync tick, an idle tick is cheap, real-text caps.

P1 ``send: deferred`` on ``kanban.linear.boards.<slug>``: a verb captures its revision as pending and returns (receipt
``linear: pending (deferred)``, exit code unchanged); ``linear-sync`` and the claim door send. An inline board is
unchanged. P2 an idle ``linear-sync`` costs at most two requests. P3 real_text caps: comment 20,000, body 50,000.
P4 (Prism ac257cafdb0d) a comment whose create landed and whose metadata write did not is confirmed by the next flush
with one comment in Linear.

Offline: W1's recorded GraphQL fake (``FakeLinear``). Synthetic boards in ``tmp_path``; no network, no credentials.
"""
from __future__ import annotations

import contextlib
import json
import sys

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_linear_out as lo
from hermes_cli import kanban_linear_transport as lt
from hermes_cli import kanban_mirror_egress as eg
from tests.hermes_cli.test_kanban_linear_transport import (  # noqa: F401
    FakeLinear, _cli_board, _rid, _transport, board)
from tests.hermes_cli.test_kanban_linear_w5 import _inject, cli

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="fcntl board sync lock")
DEFERRED_LINE = f"linear: {lo.PENDING} ({lo.DEFERRED})"


def _fresh_process(monkeypatch) -> None:
    """Viewer and Team are memoized per process: a new verb or sync tick is a new process."""
    monkeypatch.setattr(lt, "_MEMO", {})


def _linear_home(tmp_path, monkeypatch, fake, send=None) -> None:
    _inject(monkeypatch, fake)
    _cli_board(tmp_path, monkeypatch).close()
    if send is not None:
        cfg = kb.kanban_home() / "config.yaml"
        cfg.write_text(cfg.read_text(encoding="utf-8") + f"        send: {send}\n", encoding="utf-8")
    step = cli("linear-sync")   # enrols the board file
    assert step["exit"] == 0, step


def _id(step: dict) -> str:
    return json.loads(step["stdout"])["id"]


# --- P1: deferred send ----------------------------------------------------------------------------------------------

def test_a_refused_verbs_last_line_is_its_refusal_not_the_deferred_receipt(
        tmp_path, monkeypatch, all_assignees_spawnable):
    """t_329ebc48: `kanban admit <blocked card> 2>&1 | tail -1` printed `linear: pending (deferred)`: another writer had
    moved the board during the verb, so the receipt followed the refusal. The refused verb wrote nothing."""
    from hermes_cli import kanban as kc
    fake = FakeLinear()
    _linear_home(tmp_path, monkeypatch, fake, send="deferred")
    card = _id(cli("create", eg.synthetic_text(1, 3), "--assignee", "lane-a", "--json"))

    def verb(rc):
        def run(args):   # another process's write lands while this verb runs
            with contextlib.closing(kb.connect()) as conn:
                kb.add_comment(conn, card, "someone", f"note {rc}")
            print("the verb's own line")
            return rc
        monkeypatch.setitem(kc._HANDLERS, "admit", run)
        return cli("admit", card, "--host", "studio", "--reason", "r")
    refused, ok = verb(1), verb(0)
    assert refused["exit"] == 1 and refused["stdout"].splitlines()[-1] == "the verb's own line", refused
    assert ok["exit"] == 0 and ok["stdout"].splitlines()[-1] == DEFERRED_LINE, ok   # a write still says so


def test_reclaim_workspaces_json_stdout_is_only_json_when_another_writer_moved_the_board(
        tmp_path, monkeypatch, all_assignees_spawnable):
    """t_686b6520: ``reclaim-workspaces --json`` keeps its flag in ``as_json``, so the receipt landed in the JSON lines
    and the daily workspace reaper failed on it."""
    from hermes_cli import kanban_reclaim as kr
    _linear_home(tmp_path, monkeypatch, FakeLinear(), send="deferred")
    card = _id(cli("create", eg.synthetic_text(1, 3), "--assignee", "lane-a", "--json"))
    sweep, rows = kr.sweep, [{"card": "t_1", "outcome": "held"}]

    def moved(conn, **kw):   # another process's write lands while the sweep runs
        with contextlib.closing(kb.connect()) as other:
            kb.add_comment(other, card, "someone", "note")
        return [*sweep(conn, **kw), *rows]
    monkeypatch.setattr(kr, "sweep", moved)
    step = cli("reclaim-workspaces", "--dry-run", "--json")
    assert step["exit"] == 0, step
    assert [json.loads(line) for line in step["stdout"].splitlines()] == [
        *rows, {"applied": False, "total": {"held": {"bytes": 0, "cards": 1}}}], step
    assert DEFERRED_LINE in step["stderr"].splitlines(), step   # still said, beside the JSON


def test_p1_fifty_deferred_verbs_make_no_requests_then_sync_in_two_batches(
        tmp_path, monkeypatch, all_assignees_spawnable):
    fake = FakeLinear()
    _linear_home(tmp_path, monkeypatch, fake, send="deferred")
    n = len(fake.http)
    cards = []
    for i in range(10):
        _fresh_process(monkeypatch)
        step = cli("create", eg.synthetic_text(i, 3), "--assignee", "lane-a", "--json")
        assert step["exit"] == 0, step
        assert json.loads(step["stdout"])["linear"] == {"status": lo.PENDING, "reason": lo.DEFERRED}, step
        cards.append(_id(step))
    for card in cards:
        for j in range(4):
            _fresh_process(monkeypatch)
            step = cli("comment", card, eg.synthetic_text(j, 4))
            assert step["exit"] == 0, step
            assert step["stdout"].splitlines()[-1] == DEFERRED_LINE, step
    assert fake.http[n:] == [] and not fake.issues and not fake.comments          # 50 verbs, zero requests
    with contextlib.closing(kb.connect()) as conn:
        assert {lo.card_state(conn, c) for c in cards} == {lo.PENDING}

    _fresh_process(monkeypatch)
    n = len(fake.http)
    step = cli("linear-sync")
    assert step["exit"] == 0, step
    assert fake.http[n:] == ["Viewer", "Issues"] + ["ReadBatch", "WriteBatch", "ReadBatch",
                                                    "WriteBatch", "ReadBatch"] * 2, fake.http[n:]
    assert len(fake.issues) == 10 and len(fake.comments) == 40
    with contextlib.closing(kb.connect()) as conn:
        assert {lo.card_state(conn, c) for c in cards} == {lo.CONFIRMED}


def test_p1_a_verb_on_a_deferred_board_with_nothing_left_unsent_prints_no_receipt(tmp_path, monkeypatch,
                                                                                    all_assignees_spawnable):
    fake = FakeLinear()
    _linear_home(tmp_path, monkeypatch, fake, send="deferred")
    tid = _id(cli("create", "alpha card", "--assignee", "lane-a", "--json"))
    assert cli("linear-sync")["exit"] == 0
    n = len(fake.http)
    step = cli("show", tid)                                                        # writes nothing
    assert step["exit"] == 0 and "linear:" not in step["stdout"] + step["stderr"], step
    assert fake.http[n:] == []


def test_p1_a_claim_of_a_pending_card_flushes_it_first_then_claims(tmp_path, monkeypatch, all_assignees_spawnable):
    fake = FakeLinear()
    _linear_home(tmp_path, monkeypatch, fake, send="deferred")
    tid = _id(cli("create", "alpha card", "--assignee", "lane-a", "--json"))
    with contextlib.closing(kb.connect()) as conn:
        assert lo.card_state(conn, tid) == lo.PENDING and kb.get_task(conn, tid).status == "ready"
    assert not fake.issues

    real = fake.post                                                              # Linear unreachable: never
    fake.post = lambda *a, **k: (_ for _ in ()).throw(TimeoutError("synthetic: down"))   # claimed while pending
    step = cli("claim", tid)
    assert step["exit"] == 1 and lo.REFUSE_PENDING in step["stderr"], step
    with contextlib.closing(kb.connect()) as conn:
        assert kb.get_task(conn, tid).status == "ready" and lo.card_state(conn, tid) == lo.PENDING

    fake.post = real
    _fresh_process(monkeypatch)
    n = len(fake.requests)
    step = cli("claim", tid)
    assert step["exit"] == 0, step
    assert "IssueCreate" in [op for op, _ in fake.requests[n:]]                    # sent by the claim door
    with contextlib.closing(kb.connect()) as conn:
        iid = _rid(conn, "card", tid)
        assert fake.issues[iid]["state"] == "state-ready"                          # confirmed as ready, then
        assert kb.get_task(conn, tid).status == "running"                          # claimed
        assert lo.card_state(conn, tid) == lo.PENDING                              # the claim's own write waits
    assert step["stdout"].splitlines()[-1] == DEFERRED_LINE, step                  # for the sync tick


def test_p1_a_gating_parent_pending_on_a_deferred_board_is_flushed_by_the_claim_door(tmp_path, monkeypatch,
                                                                                    all_assignees_spawnable):
    fake = FakeLinear()
    _linear_home(tmp_path, monkeypatch, fake, send="deferred")
    parent = _id(cli("create", "alpha card", "--assignee", "lane-a", "--json"))
    child = _id(cli("create", "bravo card", "--assignee", "lane-a", "--json"))
    assert cli("link", parent, child)["exit"] == 0
    assert cli("linear-sync")["exit"] == 0
    step = cli("complete", parent, "--summary", "alpha bravo")                     # promotes the child
    assert step["exit"] == 0 and step["stdout"].splitlines()[-1] == DEFERRED_LINE, step
    with contextlib.closing(kb.connect()) as conn:
        assert lo.card_state(conn, parent) == lo.PENDING and kb.get_task(conn, child).status == "ready"
        assert fake.issues[_rid(conn, "card", parent)]["state"] != "state-done"
    assert cli("claim", child)["exit"] == 0                                        # the door sent the parent first
    with contextlib.closing(kb.connect()) as conn:
        assert fake.issues[_rid(conn, "card", parent)]["state"] == "state-done"
        assert lo.card_state(conn, parent) == lo.CONFIRMED and kb.get_task(conn, child).status == "running"


@pytest.mark.parametrize("send", [None, "inline"])
def test_p1_an_inline_board_sends_each_verb_immediately(tmp_path, monkeypatch, all_assignees_spawnable, send):
    """Both default and explicit inline send in a fresh process, with a second write phase only for comments."""
    fake = FakeLinear()
    _linear_home(tmp_path, monkeypatch, fake, send=send)
    seen = []
    _fresh_process(monkeypatch)
    n = len(fake.http)
    step = cli("create", "alpha card", "--assignee", "lane-a", "--json")
    assert step["exit"] == 0 and "linear" not in json.loads(step["stdout"]), step
    tid = _id(step)
    seen.append(fake.http[n:])
    for argv in (("comment", tid, "alpha bravo"), ("edit", tid, "--title", "alpha card two")):
        _fresh_process(monkeypatch)
        n = len(fake.http)
        step = cli(*argv)
        assert step["exit"] == 0 and "linear:" not in step["stdout"], step
        seen.append(fake.http[n:])
    assert seen == [["Viewer", "ReadBatch", "Team", "WriteBatch", "ReadBatch"],
                    ["Viewer", "ReadBatch", "WriteBatch", "ReadBatch", "WriteBatch", "ReadBatch"],
                    ["Viewer", "ReadBatch", "Team", "WriteBatch", "ReadBatch"]], seen
    with contextlib.closing(kb.connect()) as conn:
        assert lo.card_state(conn, tid) == lo.CONFIRMED


def test_p1_linear_sync_refuses_an_unknown_send_value_at_enrolment(tmp_path, monkeypatch):
    fake = FakeLinear()
    _inject(monkeypatch, fake)
    _cli_board(tmp_path, monkeypatch).close()
    cfg = kb.kanban_home() / "config.yaml"
    cfg.write_text(cfg.read_text(encoding="utf-8") + "        send: later\n", encoding="utf-8")
    step = cli("linear-sync")
    assert step["exit"] == 2 and "send one of inline, deferred" in step["stderr"], step
    assert fake.http == []


# --- P2: an idle sync tick ------------------------------------------------------------------------------------------

@pytest.mark.parametrize("send", [None, "deferred"])
def test_p2_an_idle_linear_sync_costs_at_most_two_requests(tmp_path, monkeypatch, all_assignees_spawnable, send):
    fake = FakeLinear()
    _linear_home(tmp_path, monkeypatch, fake, send=send)
    cli("create", "alpha card", "--assignee", "lane-a")
    assert cli("linear-sync")["exit"] == 0
    for _ in range(2):
        _fresh_process(monkeypatch)
        n = len(fake.http)
        step = cli("linear-sync")
        assert step["exit"] == 0, step
        assert fake.http[n:] == ["Viewer", "Issues"], fake.http[n:]


def test_p2_the_first_page_reads_the_team_states_and_a_flush_after_it_needs_no_team_request(
        tmp_path, monkeypatch, all_assignees_spawnable):
    assert "$teamId: String!" in lt.ISSUES_WITH_TEAM and "team(id: $teamId) { id states(first: 100)" \
        in lt.ISSUES_WITH_TEAM and lt.ISSUES_WITH_TEAM.count("issues(first:") == 1
    fake = FakeLinear()
    _linear_home(tmp_path, monkeypatch, fake, send="deferred")
    cli("create", "alpha card", "--assignee", "lane-a")
    _fresh_process(monkeypatch)
    n = len(fake.http)
    assert cli("linear-sync")["exit"] == 0
    assert fake.http[n:] == ["Viewer", "Issues", "ReadBatch", "WriteBatch", "ReadBatch"], fake.http[n:]


def test_p2_an_unreadable_team_still_fails_the_poll(tmp_path, monkeypatch, all_assignees_spawnable):
    fake = FakeLinear()
    _linear_home(tmp_path, monkeypatch, fake)
    _fresh_process(monkeypatch)
    monkeypatch.setattr(fake, "_Team", lambda v: ({"team": None}, None))
    step = cli("linear-sync")
    assert step["exit"] == 3 and "Team: pinned team not readable" in step["stdout"], step


# --- P3: real-text caps ---------------------------------------------------------------------------------------------

PROSE = "The quarterly review moved to Thursday afternoon; bring the draft agenda and the vendor notes. "


def _prose(n: int) -> str:
    return (PROSE * (n // len(PROSE) + 1))[:n - 1] + "."   # real text of exactly ``n`` characters


def test_p3_a_4048_character_comment_is_sent_on_a_real_text_board(board):
    fake = FakeLinear()
    tr = _transport(board, fake, real_text=True)
    card = kb.create_task(board, title="Quarterly review prep", body=_prose(9000))   # over the old 8,000 body cap
    text = _prose(4048)
    assert len(text) == 4048
    kb.add_comment(board, card, "lane-a", text)
    assert lo.flush_cards(board, [card], tr)[card].status == lo.CONFIRMED
    assert [c["body"] for c in fake.comments.values()] == [text]
    assert len(fake.issues[_rid(board, "card", card)]["description"]) == 9000


def test_p3_a_synthetic_board_keeps_its_caps(board):
    fake = FakeLinear()
    tr = _transport(board, fake)
    card = kb.create_task(board, title="alpha card", body="synthetic fixture note")
    words = eg.synthetic_text(7, 2000)
    short = words[:eg.MAX_COMMENT].rsplit(" ", 1)[0]
    long = words[:4040].rsplit(" ", 1)[0]
    long += " " + "7" * (4048 - len(long) - 1) if 4048 - len(long) - 1 <= 4 else ""
    while len(long) < 4048:   # pad with numbers of at most four digits, synthetic tokens
        long += " " + "7" * min(4, 4048 - len(long) - 1)
    assert len(long) == 4048 and eg.is_synthetic_text(long, max_len=10**6)
    kb.add_comment(board, card, "lane-a", short)
    kb.add_comment(board, card, "lane-a", long)
    out = lo.flush_cards(board, [card], tr)[card]
    assert out.status == lo.PENDING and out.reason.endswith("egress:field_unapproved:comment"), out
    assert [c["body"] for c in fake.comments.values()] == [short]


@pytest.mark.parametrize("field,cap", [("comment", lt.REAL_TEXT_MAX_COMMENT), ("body", lt.REAL_TEXT_MAX_BODY),
                                       ("title", lt.REAL_TEXT_MAX_TITLE)])
def test_p3_the_real_text_caps_are_20000_50000_and_512(field, cap):
    assert (lt.REAL_TEXT_MAX_COMMENT, lt.REAL_TEXT_MAX_BODY, lt.REAL_TEXT_MAX_TITLE) == (20_000, 50_000, 512)
    assert lt._project(field, _prose(cap), real_text=True) == _prose(cap)
    with pytest.raises(lt.TransportRefused, match=f"field_unapproved:{field}"):
        lt._project(field, _prose(cap + 1), real_text=True)
    with pytest.raises(lt.TransportRefused):                                        # synthetic: unchanged caps
        lt._project(field, " ".join(["alpha"] * (cap // 6 + 2)), real_text=False)


# --- P4 (Prism ac257cafdb0d): the comment landed, its metadata write did not -----------------------------------------

@pytest.mark.parametrize("how", ["alias_failed", "single_send"])
def test_p4_a_comment_whose_record_write_failed_is_confirmed_next_flush_with_one_comment(board, how):
    fake = FakeLinear()
    tr = _transport(board, fake)
    card = kb.create_task(board, title="alpha card", body="synthetic fixture note")
    assert lo.flush_cards(board, [card], tr)[card].status == lo.CONFIRMED
    kb.add_comment(board, card, "lane-a", "alpha bravo")
    (cid,) = [str(r[0]) for r in board.execute("SELECT id FROM task_comments WHERE task_id = ?", (card,))]
    fake.fail_alias["AttachmentCreate"] = "internal error on this one"
    if how == "alias_failed":
        lo.flush_cards(board, [card], tr)
    else:
        real = fake._AttachmentCreate
        fake._AttachmentCreate = lambda v: (None, "internal error on this one")
        lo.flush(board, card, tr)
        fake._AttachmentCreate = real
    fake.fail_alias.clear()
    assert len(fake.comments) == 1                                                  # the create landed
    record = next(iter(fake.issues[_rid(board, "card", card)]["attachments"].values()))["metadata"]
    assert cid not in record["comments"]                                            # its record write did not
    out = lo.flush_cards(board, [card], tr)[card]
    assert out.status == lo.CONFIRMED, out
    assert len(fake.comments) == 1                                                  # one comment, not two
    assert lo.card_state(board, card) == lo.CONFIRMED
    assert lo.flush_cards(board, [card], tr)[card].status == lo.CONFIRMED and len(fake.comments) == 1
