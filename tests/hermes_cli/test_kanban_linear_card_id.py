"""t_7cf15b0c: a card id cold recovery refuses is refused by name before anything of the card is sent.

``linear-sync --rebuild`` refuses a whole board for one task id that is not ``t_`` + 8 lowercase hex
(``kanban_linear_identity``). No verb mints such an id today, but stored cards hold one (``t_xvf_ap_pin``), so these
tests write it as SQL. Offline: the real CLI over the recorded fakes, synthetic text only.
"""
from __future__ import annotations

import contextlib
import json
import sys

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_linear_checkpoint as cp
from hermes_cli import kanban_linear_identity as lid
from hermes_cli import kanban_linear_out as lo
from hermes_cli import kanban_linear_transport as lt
from tests.hermes_cli.test_kanban_linear_checkpoint import cold, matched, refused
from tests.hermes_cli.test_kanban_linear_cli_recovery import RecoveryLinear
from tests.hermes_cli.test_kanban_linear_comment_attribution import ATTR
from tests.hermes_cli.test_kanban_linear_native_observation import _rel
from tests.hermes_cli.test_kanban_linear_real_board import MUTATING, _counts, _ops
from tests.hermes_cli.test_kanban_linear_transport import _cli_board, _rid
from tests.hermes_cli.test_kanban_linear_w5 import _inject, cli

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="fcntl board sync lock")

BAD = "t_xvf_ap_pin"
LINE = f"pending {BAD}: card {BAD}: linear_card_id"


def _sql(sql: str, *params) -> None:
    with contextlib.closing(kb.connect()) as conn, conn:
        conn.execute(sql, params)


def _add_bad(status: str = "ready") -> None:
    _sql("INSERT INTO tasks (id, title, body, status, created_at) VALUES (?, 'bravo card', 'synthetic note', ?, 0)",
         BAD, status)
    _sql("INSERT INTO task_comments (task_id, author, body, created_at) VALUES (?, 'lane-a', 'synthetic comment one', 1)", BAD)


def _sync(*flags: str) -> dict:
    lt._MEMO.clear()   # a sync tick is a new process
    return cli("linear-sync", *flags)


def _sent() -> set:
    with contextlib.closing(kb.connect()) as conn:
        return {(k, key) for k, key in conn.execute("SELECT kind, key FROM kanban_linear_out_sent")}


def _witness() -> str:
    return cp.read(cp._path(kb.kanban_db_path()))["state"]


@pytest.fixture
def board(tmp_path, monkeypatch, all_assignees_spawnable):
    """(fake, good card): a checkpointed linear board, not enrolled yet."""
    fake = RecoveryLinear()
    _inject(monkeypatch, fake)
    conn = _cli_board(tmp_path, monkeypatch)
    cfg = kb.kanban_home() / "config.yaml"
    cfg.write_text(cfg.read_text() + "        recovery_checkpoint: true\n        send: deferred\n")
    with contextlib.closing(conn):
        good = kb.create_task(conn, title="alpha card", body="synthetic note", assignee="lane-a")
    return fake, good


@pytest.fixture
def enrolled_before(board, monkeypatch):
    """The same board as the code before this rule left it: the bad card sent, the checkpoint clean."""
    fake, good = board
    _add_bad()
    with monkeypatch.context() as old:
        old.setattr(lo, "recoverable_task_id", lambda task_id: True, raising=False)
        step = _sync()
    assert step["exit"] == 0 and "checkpoint: confirmed" in step["stdout"] and _witness() == "clean", step
    return fake, good


def _never_left(fake) -> None:
    assert BAD not in json.dumps(fake.requests) and "bravo card" not in json.dumps(fake.requests)
    assert "synthetic comment one" not in json.dumps(fake.requests)


def test_dry_run_names_the_card_and_counts_only_the_others(board):
    fake, _good = board
    _add_bad()
    dry = _sync("--dry-run")
    assert dry["exit"] == 3 and LINE in dry["stdout"].splitlines(), dry
    assert _counts(dry["stdout"])["cards"] == 1 and _counts(dry["stdout"])["comments"] == 0
    assert not set(_ops(fake)) & set(MUTATING)


def test_enrolment_sends_the_others_and_certifies_nothing(board, tmp_path, monkeypatch):
    """Before the fix: exit 0, ``checkpoint: confirmed``, and the cold rebuild below refused the whole board."""
    fake, good = board
    _add_bad()
    for _ in range(2):   # the enrolling run and every later tick
        step = _sync()
        assert step["exit"] == 3 and LINE in step["stdout"].splitlines(), step
        assert "checkpoint: confirmed" not in step["stdout"] and _witness() == "pending"
    _never_left(fake)
    assert _sent() == {("card", good)}   # no remote id is reserved for the refused card either
    with contextlib.closing(kb.connect()) as conn:
        assert lo.card_state(conn, good) == lo.CONFIRMED and lo.card_state(conn, BAD) == lo.PENDING
    cold(tmp_path, monkeypatch)
    refused("checkpoint is pending")


def test_a_card_added_after_enrolment_is_refused_at_send(board):
    fake, _good = board
    assert _sync()["exit"] == 0 and _witness() == "clean"
    _add_bad()
    step = _sync()
    assert step["exit"] == 3 and LINE in step["stdout"].splitlines() and _witness() == "pending", step
    _never_left(fake)


def test_every_send_path_decides_it_not_only_the_sync_loop(board):
    """The claim door and an inline verb flush through these two, without the sync loop's own listing."""
    fake, _good = board
    assert _sync()["exit"] == 0
    _add_bad()
    n = len(fake.requests)
    with contextlib.closing(kb.connect()) as conn:
        tr = lt.build(lo.linear_settings(conn)[1]).bind(conn)
        want = lo.Outcome(lo.PENDING, f"card {BAD}: linear_card_id")
        assert lo.flush(conn, BAD, tr) == want
        assert lo.flush_cards(conn, [BAD], tr) == {BAD: want}
    assert not set(_ops(fake, n)) & set(MUTATING)
    assert cli("claim", BAD)["exit"] != 0
    _never_left(fake)


@pytest.mark.parametrize("bad_is_parent", [True, False])
def test_a_link_naming_the_card_waits_with_it(board, bad_is_parent):
    """A link lives in the child's record and names both cards, so it would carry the id out on a good card."""
    fake, good = board
    _add_bad("done" if bad_is_parent else "ready")   # a closed gating parent is still in scope
    parent, child = (BAD, good) if bad_is_parent else (good, BAD)
    _sql("INSERT INTO task_links (parent_id, child_id, kind) VALUES (?, ?, 'blocks')", parent, child)
    step = _sync()
    assert step["exit"] == 3 and LINE in step["stdout"].splitlines(), step
    assert f"pending {good}: link {parent}>{child}: linear_card_id:{BAD}" in step["stdout"].splitlines(), step
    _never_left(fake)
    assert _sent() == {("card", good)}


def test_closing_the_card_before_enrolment_leaves_a_recoverable_board(board, tmp_path, monkeypatch):
    """Out of scope, the id is history: nothing is refused for it."""
    _fake, _good = board
    _add_bad("archived")
    assert _sync("--dry-run")["exit"] == 0
    step = _sync()
    assert step["exit"] == 0 and "checkpoint: confirmed" in step["stdout"] and "linear_card_id" not in step["stdout"]
    cold(tmp_path, monkeypatch)
    matched()


def test_the_way_out_after_enrolment_is_unenrol_close_and_enrol_again(board, tmp_path, monkeypatch):
    """Closing the card alone does not take it out of an enrollment's scope; a fresh enrollment leaves it out."""
    _fake, good = board
    _add_bad()
    assert _sync()["exit"] == 3
    _sql("UPDATE tasks SET status = 'archived' WHERE id = ?", BAD)
    step = _sync()
    assert step["exit"] == 3 and LINE in step["stdout"].splitlines(), step
    out = cli("linear-unenrol", "--name", BAD)
    assert out["exit"] == 0, out
    step = _sync()
    assert step["exit"] == 0 and "checkpoint: confirmed" in step["stdout"] and _sent() == {("card", good)}, step
    cold(tmp_path, monkeypatch)
    matched()


def test_a_board_enrolled_before_the_rule_loses_its_clean_checkpoint(enrolled_before, tmp_path, monkeypatch):
    """Nothing is pending there and the witness is clean, so only a scope check can see it."""
    fake, _good = enrolled_before
    n = len(fake.requests)
    step = _sync()
    assert step["exit"] == 3 and LINE in step["stdout"].splitlines() and _witness() == "pending", step
    assert not set(_ops(fake, n)) & set(MUTATING)
    boot = _sync("--checkpoint-bootstrap")
    assert boot["exit"] == 3 and f"card {BAD}: linear_card_id" in boot["stdout"] and _witness() == "pending", boot
    cold(tmp_path, monkeypatch)
    refused("checkpoint is pending")


@pytest.mark.parametrize("bad_blocks_by", [None, "link", "native"])
def test_a_card_sent_before_the_rule_cannot_be_claimed(board, monkeypatch, bad_blocks_by):
    """Everything is confirmed there, so no flush runs: the claim gate itself has to ask the rule. The bad card is the
    claimed one, its completed parent by a local link, or its completed parent by a relation only Linear holds."""
    fake, good = board
    _add_bad("done" if bad_blocks_by == "link" else "ready")
    target, code = (good, "linear_parent_card_id") if bad_blocks_by else (BAD, "linear_card_id")
    if bad_blocks_by == "link":
        _sql("INSERT INTO task_links (parent_id, child_id, kind) VALUES (?, ?, 'blocks')", BAD, good)
    with monkeypatch.context() as old:
        old.setattr(lo, "recoverable_task_id", lambda task_id: True, raising=False)
        assert _sync()["exit"] == 0
        if bad_blocks_by == "native":   # with no local link, a card already done at enrolment is never sent
            _sql("UPDATE tasks SET status = 'done' WHERE id = ?", BAD)
            assert _sync()["exit"] == 0
    with contextlib.closing(kb.connect()) as conn:
        assert not lo.unconfirmed(conn, good) and not lo.unconfirmed(conn, BAD)
        bad_issue, good_issue = _rid(conn, "card", BAD), _rid(conn, "card", good)
    if bad_blocks_by == "native":
        observe = fake._IssueNativeObservation

        def blocked(v):
            result, error = observe(v)
            edge = _rel("rel-a", "blocks", bad_issue, good_issue)
            edge["issue"]["state"] = {"type": "completed"}
            result["issue"]["inverseRelations"]["nodes"].append(edge)
            return result, error

        monkeypatch.setattr(fake, "_IssueNativeObservation", blocked)
    n = len(fake.requests)
    out = cli("claim", target)
    assert out["exit"] != 0 and f"cannot claim {target}: {code}" in out["stdout"] + out["stderr"], out
    assert _ops(fake, n) == ([lt.NATIVE_OBSERVATION_OP] if bad_blocks_by == "native" else [])
    with contextlib.closing(kb.connect()) as conn:
        assert kb.get_task(conn, target).status == "ready"
        payload = conn.execute("SELECT payload FROM task_events WHERE task_id = ? AND kind = 'claim_rejected'",
                               (target,)).fetchall()
    assert [json.loads(r[0])["reason"] for r in payload] == [code]


def test_bootstrap_alone_does_not_call_a_clean_checkpoint_clean(enrolled_before):
    boot = _sync("--checkpoint-bootstrap")
    assert boot["exit"] == 3 and f"card {BAD}: linear_card_id" in boot["stdout"] and _witness() == "pending", boot


def test_attribution_upgrade_does_not_write_the_card(enrolled_before):
    fake, _good = enrolled_before
    cfg = kb.kanban_home() / "config.yaml"
    cfg.write_text(cfg.read_text() + ATTR)
    n = len(fake.requests)
    step = _sync("--attribution-upgrade")
    assert step["exit"] == 3 and f"attribution: card {BAD}: refused: linear_card_id" in step["stdout"], step
    assert "checkpoint: confirmed" not in step["stdout"] and not set(_ops(fake, n)) & set(MUTATING)


@pytest.mark.parametrize("task_id", ["t_0123abcd", BAD, "t_0123ABCD", "t_0123abc", "t_0123abcde", "t_0123abcd\n", "", None])
def test_the_send_rule_is_the_recovery_rule(task_id):
    """One predicate: what is refused before send is exactly what the identity plan refuses."""
    enrollment = lid.li.Enrollment("ns", "org", "team")
    iid = "00000000-0000-4000-8000-000000000001"
    scope = ("ns", "org", "team", iid)
    try:
        lid.plan_identities(enrollment, [lid.ScopedIssue(*scope, lid.MIGRATED)], [lid.MigrationBinding(*scope, task_id)])
        planned = True
    except lid.IdentityPlanError:
        planned = False
    assert planned is lid.recoverable_task_id(task_id) is (task_id == "t_0123abcd")
