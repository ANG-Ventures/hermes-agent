"""Linear native intake through ``kanban linear-sync`` (t_4cc00b6b).

An issue a person creates in the enrolled team becomes exactly one local card: admitted (``triage``) when its creator
is on ``kanban.linear.boards.<slug>.intake_creators``, staged-blocked with a visible reason otherwise, skipped as
before when the list is absent. Offline: Linear is W1's recorded GraphQL fake (``FakeLinear``; a JSON-file copy for
the two-process proof), synthetic boards and text under ``tmp_path``, no network, no credentials.
"""
from __future__ import annotations

import contextlib
import json
import sys

import pytest

from hermes_cli import kanban_backend_setting as kbs
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_capture as cap
from hermes_cli import kanban_linear_in as li
from hermes_cli import kanban_linear_intake as kli
from hermes_cli import kanban_linear_out as lo
from hermes_cli import kanban_linear_transport as lt
from tests.hermes_cli.test_kanban_linear_cli_recovery import RecoveryLinear
from tests.hermes_cli.test_kanban_linear_transport import (FakeLinear, ME, NS, ORG, PERSON, TEAM, _cli_board, _rid)
from tests.hermes_cli.test_kanban_linear_w5 import _child, _inject, _store, cli

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="fcntl board sync lock")

NATIVE = "1a2b3c4d-5e6f-4a7b-8c9d-0e1f2a3b4c5d"
NATIVE_B = "2b3c4d5e-6f70-4b8c-9dae-1f2a3b4c5d6e"
TITLE, DESC = "alpha bravo card", "synthetic fixture note\nalpha card"
STRANGER = "user-stranger"


def _board(tmp_path, monkeypatch, creators=None, scope=kbs.DEDICATED_TEAM):
    """A Linear board; ``creators`` (a list) writes ``intake_creators``, None leaves it out (intake off); ``scope``
    writes ``intake_scope`` (None leaves it out)."""
    _cli_board(tmp_path, monkeypatch).close()
    if creators is not None:
        cfg = kb.kanban_home() / "config.yaml"
        cfg.write_text(cfg.read_text(encoding="utf-8") + f"        intake_creators: {json.dumps(creators)}\n"
                       + (f"        intake_scope: {scope}\n" if scope else ""), encoding="utf-8")


def _native(fake, iid=NATIVE, creator=PERSON, title=TITLE, description=DESC):
    """An issue a person created in the team: no record of ours."""
    fake.issues[iid] = {"id": iid, "title": title, "description": description, "priority": 2, "team": TEAM,
                        "state": "state-todo", "creator": creator, "attachments": {}, "history": [],
                        "updatedAt": fake._now()}


def _cards(conn) -> list:
    return [r[0] for r in conn.execute("SELECT id FROM tasks ORDER BY id")]


def _candidate(conn, iid=NATIVE) -> str:
    return kli.candidate_task_id(kli.Enrollment(cap.enrollment(conn).enrollment_id, ORG, TEAM), iid)


def _record(fake, iid=NATIVE):
    nodes = list(fake.issues[iid]["attachments"].values())
    return nodes[0]["metadata"] if nodes else None


# --- 1. admitted: one triage card, the record written onto the person's issue -------------------------------------

def test_admitted_creator_yields_one_triage_card_and_the_flush_writes_the_record_on_that_issue(
        tmp_path, monkeypatch, all_assignees_spawnable):
    fake = FakeLinear()
    _inject(monkeypatch, fake)
    _board(tmp_path, monkeypatch, creators=[PERSON])
    _native(fake)
    step = cli("linear-sync")
    assert step["exit"] == 0, step
    with contextlib.closing(kb.connect()) as conn:
        assert _cards(conn) == [card := _candidate(conn)]
        task = kb.get_task(conn, card)
        assert task.status == "triage" and task.assignee is None and task.priority == 0
        assert kli.decode_card(task.title, task.body) == (TITLE, DESC)   # the local text stays the intake encoding
        assert lo.card_state(conn, card) == lo.CONFIRMED
        assert _rid(conn, "card", card) == NATIVE
    assert f"intake: created {card} (triage) from issue {NATIVE}" in step["stdout"]
    assert "native: skipped" not in step["stdout"]
    # the person's issue is the card's: no second issue, its text untouched, the record on it names the card
    assert list(fake.issues) == [NATIVE] and "IssueCreate" not in fake.ops()
    assert (fake.issues[NATIVE]["title"], fake.issues[NATIVE]["description"]) == (TITLE, DESC)
    meta = _record(fake)
    assert meta["task_id"] == card and meta["native"] == NATIVE
    assert (meta["card"]["title"], meta["card"]["src"]) == (TITLE, DESC)
    assert fake.issues[NATIVE]["state"] == "state-todo" and fake.issues[NATIVE]["priority"] == 2
    assert "IssueUpdate" not in fake.ops()
    assert meta["native_kept"] == {"status": "Todo", "priority": 2}

    # replay: the next syncs read the issue again (and once more after a person's comment) and mint nothing
    fake.person_comment(NATIVE, "8192a3b4-c5d6-4be2-93a4-7f8091a2b3c4", "a person wrote this")
    for _ in range(2):
        again = cli("linear-sync")
        assert again["exit"] == 0 and "intake: created" not in again["stdout"], again
    with contextlib.closing(kb.connect()) as conn:
        assert _cards(conn) == [card]
        task = kb.get_task(conn, card)
        assert kli.decode_card(task.title, task.body) == (TITLE, DESC)   # no spurious import of its own text
        assert [c.body for c in kb.list_comments(conn, card)] == ["a person wrote this"]
        assert lo.card_state(conn, card) == lo.CONFIRMED
    assert list(fake.issues) == [NATIVE] and len(fake.comments) == 1   # the person's comment is never sent back


def test_a_person_edit_after_intake_flows_through_the_inbound_path(tmp_path, monkeypatch, all_assignees_spawnable):
    fake = FakeLinear()
    _inject(monkeypatch, fake)
    _board(tmp_path, monkeypatch, creators=[PERSON])
    _native(fake)
    assert cli("linear-sync")["exit"] == 0
    fake.person_edit(NATIVE, description="synthetic record green")
    step = cli("linear-sync")
    assert step["exit"] == 0, step
    with contextlib.closing(kb.connect()) as conn:
        card = _candidate(conn)
        task = kb.get_task(conn, card)
        assert task.body.endswith("synthetic record green") and kli.TITLE_PREFIX not in task.body
        assert task.title.startswith(kli.TITLE_PREFIX)   # the title Linear still holds is the card's own: untouched
        assert lo.card_state(conn, card) == lo.CONFIRMED
    assert fake.issues[NATIVE]["title"] == TITLE and "IssueCreate" not in fake.ops()


# --- 2. admission: not listed, unknown creator, no list --------------------------------------------------------------

@pytest.mark.parametrize("creator,why", [(STRANGER, li.NOT_ADMITTED.format(who=STRANGER)),
                                         (None, li.CREATOR_UNKNOWN)])
def test_a_creator_not_admitted_stays_staged_blocked_with_the_hold_reason(tmp_path, monkeypatch,
                                                                          all_assignees_spawnable, creator, why):
    fake = RecoveryLinear()   # its issue node keeps a null creator as null
    _inject(monkeypatch, fake)
    _board(tmp_path, monkeypatch, creators=[PERSON])
    _native(fake, creator=creator)
    step = cli("linear-sync")
    assert step["exit"] == 0, step
    with contextlib.closing(kb.connect()) as conn:
        assert _cards(conn) == [card := _candidate(conn)]
        assert kb.get_task(conn, card).status == "blocked"
        assert kb._latest_block_reason(conn, card) == why
        assert lo.card_state(conn, card) == lo.CONFIRMED
    assert fake.issues[NATIVE]["state"] == "state-todo" and fake.issues[NATIVE]["priority"] == 2
    assert "IssueCreate" not in fake.ops() and "IssueUpdate" not in fake.ops()
    assert _record(fake)["native_kept"] == {"status": "Todo", "priority": 2}
    assert f"intake: staged {card}: {why}" in step["stdout"]
    show = cli("show", card, "--json")
    assert show["exit"] == 0 and json.loads(show["stdout"])["task"]["status"] == "blocked"
    again = cli("linear-sync")
    assert again["exit"] == 0 and "intake: staged" not in again["stdout"]
    with contextlib.closing(kb.connect()) as conn:
        assert _cards(conn) == [card] and kb.get_task(conn, card).status == "blocked"


def test_no_intake_creators_list_keeps_native_issues_skipped(tmp_path, monkeypatch, all_assignees_spawnable):
    fake = FakeLinear()
    _inject(monkeypatch, fake)
    _board(tmp_path, monkeypatch)
    _native(fake)
    step = cli("linear-sync")
    assert step["exit"] == 0 and "native: skipped 1 issue(s)" in step["stdout"], step
    with contextlib.closing(kb.connect()) as conn:
        assert _cards(conn) == []
    assert not [op for op, _ in fake.requests if not lt.DOCS[op].startswith("query")]


def test_an_empty_list_turns_intake_on_and_admits_nobody(tmp_path, monkeypatch, all_assignees_spawnable):
    fake = FakeLinear()
    _inject(monkeypatch, fake)
    _board(tmp_path, monkeypatch, creators=[])
    _native(fake)
    assert cli("linear-sync")["exit"] == 0
    with contextlib.closing(kb.connect()) as conn:
        assert [kb.get_task(conn, c).status for c in _cards(conn)] == ["blocked"]


def test_our_own_unrecorded_create_and_an_unreadable_issue_are_never_minted(tmp_path, monkeypatch,
                                                                             all_assignees_spawnable):
    fake = FakeLinear()
    _inject(monkeypatch, fake)
    _board(tmp_path, monkeypatch, creators=[PERSON, ME])
    _native(fake, creator=ME)                      # this app's create whose record never landed
    _native(fake, iid=NATIVE_B, title=None)        # a person's issue with no readable title
    step = cli("linear-sync")
    assert step["exit"] == 3 and "native: skipped 1 issue(s)" in step["stdout"], step
    assert f"intake: held issue {NATIVE_B}: egress:field_unapproved:title" in step["stdout"], step
    with contextlib.closing(kb.connect()) as conn:
        assert _cards(conn) == []


def test_a_malformed_list_is_refused_at_first_enrolment(tmp_path, monkeypatch):
    fake = FakeLinear()
    _inject(monkeypatch, fake)
    _cli_board(tmp_path, monkeypatch).close()
    cfg = kb.kanban_home() / "config.yaml"
    cfg.write_text(cfg.read_text(encoding="utf-8") + "        intake_creators: user-person\n", encoding="utf-8")
    step = cli("linear-sync")
    assert step["exit"] == 2 and "intake_creators a list of Linear user ids" in step["stderr"], step
    assert kbs.intake_creators({"intake_creators": "user-person"}) is None
    assert kbs.intake_creators({"intake_creators": ["b", "a", "a"]}) == ("a", "b")


# --- 3. collision and tombstone: held, reported rc 3, never mapped onto another card -------------------------------

def test_a_stable_id_collision_is_held_and_reported_every_sync(tmp_path, monkeypatch, all_assignees_spawnable):
    fake = FakeLinear()
    _inject(monkeypatch, fake)
    _board(tmp_path, monkeypatch, creators=[PERSON])
    assert cli("linear-sync")["exit"] == 0   # enrols; nothing in Linear yet
    with contextlib.closing(kb.connect()) as conn:
        candidate = _candidate(conn)
        occupant = kb.create_task(conn, title="bravo charlie card", body="", _fixed_id=kb._FixedTaskId(candidate))
    assert cli("linear-sync")["exit"] == 0   # the occupant goes to Linear as its own issue
    issues = set(fake.issues)
    _native(fake)
    for _ in range(2):
        step = cli("linear-sync")
        assert step["exit"] == 3, step
        assert f"intake: held issue {NATIVE} (id {candidate}): candidate_occupied:" in step["stdout"]
    with contextlib.closing(kb.connect()) as conn:
        assert _cards(conn) == [occupant] and kb.get_task(conn, occupant).title == "bravo charlie card"
        assert _rid(conn, "card", occupant) != NATIVE
    assert _record(fake) is None and set(fake.issues) == issues | {NATIVE}


def test_a_tombstoned_receipt_is_held_and_never_re_minted(tmp_path, monkeypatch, all_assignees_spawnable):
    fake = FakeLinear()
    _inject(monkeypatch, fake)
    _board(tmp_path, monkeypatch, creators=[PERSON])
    assert cli("linear-sync")["exit"] == 0
    with contextlib.closing(kb.connect()) as conn:
        card = _candidate(conn)
        with kb.write_txn(conn):   # an earlier intake of this issue whose card was purged: identity-only tombstone
            conn.execute(kli._DDL)
            conn.execute("INSERT INTO linear_intake_receipts (enrollment_id, workspace_id, team_id, issue_id, task_id,"
                         " created_at, purged_at) VALUES (?, ?, ?, ?, ?, 1, 1)",
                         (cap.enrollment(conn).enrollment_id, ORG, TEAM, NATIVE, card))
    _native(fake)
    step = cli("linear-sync")
    assert step["exit"] == 3 and f"intake: held issue {NATIVE} (id {card}): receipt_tombstoned" in step["stdout"]
    with contextlib.closing(kb.connect()) as conn:
        assert _cards(conn) == []


# --- 3b. scope: an unmarked issue is taken in only on a team proven to be this board's -------------------------------

def test_no_dedicated_team_scope_holds_every_native_issue_until_it_is_set(tmp_path, monkeypatch,
                                                                         all_assignees_spawnable):
    fake = FakeLinear()
    _inject(monkeypatch, fake)
    _board(tmp_path, monkeypatch, creators=[PERSON], scope=None)
    _native(fake)
    for _ in range(2):   # the cursor stays: reported on every sync, nothing minted
        step = cli("linear-sync")
        assert step["exit"] == 3 and f"intake: held issue {NATIVE}: scope_unproven" in step["stdout"], step
    with contextlib.closing(kb.connect()) as conn:
        assert _cards(conn) == []
    cfg = kb.kanban_home() / "config.yaml"
    cfg.write_text(cfg.read_text(encoding="utf-8") + f"        intake_scope: {kbs.DEDICATED_TEAM}\n",
                   encoding="utf-8")
    step = cli("linear-sync")   # the held page replays: the issue is taken in now
    assert step["exit"] == 0 and "intake: created" in step["stdout"], step
    with contextlib.closing(kb.connect()) as conn:
        assert [kb.get_task(conn, c).status for c in _cards(conn)] == ["triage"]


def test_a_team_another_board_also_names_is_shared_and_held(tmp_path, monkeypatch, all_assignees_spawnable):
    fake = FakeLinear()
    _inject(monkeypatch, fake)
    _board(tmp_path, monkeypatch, creators=[PERSON])
    cfg = kb.kanban_home() / "config.yaml"
    cfg.write_text(cfg.read_text(encoding="utf-8") + f"      other:\n        namespace: other-ns\n"
                   f"        team_id: {TEAM}\n        workspace_id: {ORG}\n", encoding="utf-8")
    _native(fake)
    step = cli("linear-sync")
    assert step["exit"] == 3 and "team_shared: team also configured for board(s) other" in step["stdout"], step
    with contextlib.closing(kb.connect()) as conn:
        assert _cards(conn) == []


def test_an_issue_carrying_another_namespaces_record_is_never_taken_in(tmp_path, monkeypatch,
                                                                       all_assignees_spawnable):
    fake = FakeLinear()
    _inject(monkeypatch, fake)
    _board(tmp_path, monkeypatch, creators=[PERSON])
    _native(fake)
    url = f"{lt.URL_ROOT}other-ns/t_0badc0de"
    fake.issues[NATIVE]["attachments"][url] = {"id": "att-1", "url": url, "metadata": {"schema": lt.SCHEMA}}
    step = cli("linear-sync")
    assert step["exit"] == 0 and "native: skipped 1 issue(s)" in step["stdout"], step
    with contextlib.closing(kb.connect()) as conn:
        assert _cards(conn) == []


@pytest.mark.parametrize("evidence,reason", [
    ("later-page", "attachments_unproven"), ("missing-page-info", "attachments_unproven"),
    ("malformed-page-info", "attachments_unproven"), ("missing-revision", "revision_unproven"),
    ("malformed-revision", "revision_unproven"),
])
def test_native_intake_requires_complete_wire_evidence(tmp_path, monkeypatch, evidence, reason):
    class EvidenceLinear(FakeLinear):
        def _Issues(self, v):
            data, err = super()._Issues(v)
            for node in data["issues"]["nodes"]:
                attachments = node["attachments"]
                if evidence == "later-page":
                    node["attachments"] = {"nodes": attachments["nodes"][:50], "pageInfo": {"hasNextPage": True}}
                elif evidence == "missing-page-info":
                    del attachments["pageInfo"]
                elif evidence == "malformed-page-info":
                    attachments["pageInfo"] = {"hasNextPage": "false"}
                elif evidence == "missing-revision":
                    del node["updatedAt"]
                else:
                    node["updatedAt"] = "bogus"
            return data, err

    fake = EvidenceLinear()
    _inject(monkeypatch, fake)
    _board(tmp_path, monkeypatch, creators=[PERSON])
    _native(fake)
    if evidence == "later-page":
        for i in range(50):
            url = f"https://example.invalid/{i}"
            fake.issues[NATIVE]["attachments"][url] = {"id": str(i), "url": url, "metadata": None}
        url = f"{lt.URL_ROOT}other-ns/t_0badc0de"
        fake.issues[NATIVE]["attachments"][url] = {"id": "51", "url": url, "metadata": {"schema": lt.SCHEMA}}
    before = json.dumps(fake.issues)
    step = cli("linear-sync")
    assert step["exit"] == 3 and f"intake: held issue {NATIVE}: {reason}" in step["stdout"], step
    assert "attachments(first: 50) { nodes { id url metadata } pageInfo { hasNextPage" in fake.issue_queries[0]
    with contextlib.closing(kb.connect()) as conn:
        assert _cards(conn) == []
    assert json.dumps(fake.issues) == before
    assert not {"IssueCreate", "IssueUpdate", "AttachmentCreate"} & set(fake.ops())


@pytest.mark.parametrize("state,kind", [("state-done", "completed"), ("state-archived", "canceled")])
def test_terminal_native_issue_binds_without_admitting_or_reopening(tmp_path, monkeypatch, state, kind):
    fake = FakeLinear()
    _inject(monkeypatch, fake)
    _board(tmp_path, monkeypatch, creators=[PERSON])
    _native(fake)
    fake.person_edit(NATIVE, state=state, priority=1)
    step = cli("linear-sync")
    assert step["exit"] == 0 and f"workflow state is {kind}; staged, not admitted" in step["stdout"], step
    with contextlib.closing(kb.connect()) as conn:
        assert _cards(conn) == [card := _candidate(conn)]
        task = kb.get_task(conn, card)
        assert (task.status, task.priority, task.assignee) == ("blocked", 0, None)
        assert lo.card_state(conn, card) == lo.CONFIRMED
    assert (fake.issues[NATIVE]["state"], fake.issues[NATIVE]["priority"]) == (state, 1)
    assert not {"IssueCreate", "IssueUpdate"} & set(fake.ops())


def test_first_bind_preserves_an_edit_between_poll_and_write(tmp_path, monkeypatch):
    class RacingLinear(FakeLinear):
        def _ReadBatch(self, v):
            if v["issues"] and not self.issues[NATIVE]["attachments"]:
                self.person_edit(NATIVE, state="state-running", priority=1)
            return super()._ReadBatch(v)

    fake = RacingLinear()
    _inject(monkeypatch, fake)
    _board(tmp_path, monkeypatch, creators=[PERSON])
    _native(fake)
    assert cli("linear-sync")["exit"] == 0
    assert _record(fake)["native_kept"] == {"status": "Running", "priority": 1}
    assert (fake.issues[NATIVE]["state"], fake.issues[NATIVE]["priority"]) == ("state-running", 1)
    assert not {"IssueCreate", "IssueUpdate"} & set(fake.ops())


@pytest.mark.parametrize("description,reason", [("origin: vendor notes\n\nPlan B", lo.ORIGIN_LINE),
                                                 ("x" * 50001, "native_text_rejected")], ids=["origin", "oversize"])
def test_bound_native_rejected_description_survives_status_revert(tmp_path, monkeypatch, all_assignees_spawnable,
                                                                 description, reason):
    fake = FakeLinear()
    _inject(monkeypatch, fake)
    _board(tmp_path, monkeypatch, creators=[PERSON])
    cfg = kb.kanban_home() / "config.yaml"
    cfg.write_text(cfg.read_text() + '        real_text: {approved_ref: "12345678901234567"}\n')
    _native(fake)
    assert cli("linear-sync")["exit"] == 0
    with kb.connect_closing() as conn:
        card = _candidate(conn)
    for args in [("assign", card, "lane-a"), ("triage-resolve", card, "--to", "todo", "--reason", "alpha bravo")]:
        step = cli(*args)
        assert step["exit"] == 0, step
    step = cli("linear-sync")
    assert step["exit"] == 0, step
    with kb.connect_closing() as conn:
        assert kb.get_task(conn, card).status == "ready"
        assert lo.card_state(conn, card) == lo.CONFIRMED
    fake.person_edit(NATIVE, state="state-done")
    assert cli("linear-sync")["exit"] == 3
    with kb.connect_closing() as conn:
        assert lo.conflict_hold(conn, card)
    fake.person_edit(NATIVE, state="state-ready", description=description)
    for _ in range(2):
        assert cli("linear-sync")["exit"] == 3
        step = cli("claim", card)
        assert step["exit"] != 0 and "linear_conflict" in step["stderr"], step
        with kb.connect_closing() as conn:
            assert conn.execute("SELECT count(*) FROM task_runs").fetchone()[0] == 0
            row = conn.execute("SELECT reason FROM kanban_linear_out_conflict WHERE key=?", (card,)).fetchone()
            assert row[0] == reason


@pytest.mark.parametrize("moved", [False, True])
def test_local_rewrite_after_intake_never_overwrites_workflow_and_holds_a_later_move(tmp_path, monkeypatch, moved):
    """The state the issue was taken in with is no request; a person's later move is one (t_4ddd96ba: it was lost)."""
    fake = FakeLinear()
    _inject(monkeypatch, fake)
    _board(tmp_path, monkeypatch, creators=[PERSON])
    _native(fake)
    assert cli("linear-sync")["exit"] == 0
    state = "state-running" if moved else "state-todo"
    fake.person_edit(NATIVE, state=state, priority=1)
    with contextlib.closing(kb.connect()) as conn:
        card = _candidate(conn)
        kb.edit_task(conn, card, title="bravo charlie card", body="synthetic fixture note\n")
    step = cli("linear-sync")
    assert step["exit"] == (3 if moved else 0), step
    assert (f"{card}: status_request local=triage linear=Running" in step["stdout"]) == moved
    updates = [v["input"] for op, v in fake.requests if op == "IssueUpdate"]
    assert updates == ([] if moved else [{"title": "bravo charlie card", "description": "synthetic fixture note\n"}])
    assert (fake.issues[NATIVE]["state"], fake.issues[NATIVE]["priority"]) == (state, 1)
    with contextlib.closing(kb.connect()) as conn:
        assert (kb.get_task(conn, card).status, kb.get_task(conn, card).priority) == ("triage", 0)
        assert lo.card_state(conn, card) == (lo.CONFLICT if moved else lo.CONFIRMED)
    if moved:   # back on the state it was taken in with: the hold goes and the text is sent
        fake.person_edit(NATIVE, state="state-todo")
        assert cli("linear-sync")["exit"] == 0
        with contextlib.closing(kb.connect()) as conn:
            assert lo.card_state(conn, card) == lo.CONFIRMED
        assert fake.issues[NATIVE]["title"] == "bravo charlie card"


def test_recorded_native_rechecks_admission_but_still_imports_comments(tmp_path, monkeypatch):
    fake = FakeLinear()
    _inject(monkeypatch, fake)
    _board(tmp_path, monkeypatch, creators=[])
    _native(fake)
    assert cli("linear-sync")["exit"] == 0
    cfg = kb.kanban_home() / "config.yaml"
    cfg.write_text(cfg.read_text().replace("intake_creators: []", f"intake_creators: [{PERSON}]"))
    fake.person_comment(NATIVE, NATIVE_B, "a person wrote this")
    step = cli("linear-sync")
    assert step["exit"] == 3 and "revision_changed" in step["stdout"], step
    with contextlib.closing(kb.connect()) as conn:
        assert _cards(conn) == [card := _candidate(conn)]
        assert kb.get_task(conn, card).status == "blocked"
        assert [c.body for c in kb.list_comments(conn, card)] == ["a person wrote this"]


def test_native_record_for_missing_card_does_not_fall_back_to_generic_intake(tmp_path, monkeypatch):
    fake = FakeLinear()
    _inject(monkeypatch, fake)
    _board(tmp_path, monkeypatch, creators=[PERSON])
    _native(fake)
    assert cli("linear-sync")["exit"] == 0
    with contextlib.closing(kb.connect()) as conn:
        old_enrollment = cap.enrollment(conn).enrollment_id
        card = _candidate(conn)
    assert cli("linear-unenrol")["exit"] == 0
    with contextlib.closing(kb.connect()) as conn:
        assert kb.delete_task(conn, card)
        assert conn.execute("SELECT purged_at FROM linear_intake_receipts WHERE task_id = ?", (card,)).fetchone()[0]
    fake.person_comment(NATIVE, NATIVE_B, "a person wrote this")
    step = cli("linear-sync")
    assert step["exit"] == 3 and "native_card_missing" in step["stdout"], step
    with contextlib.closing(kb.connect()) as conn:
        assert _cards(conn) == [] and cap.enrollment(conn).enrollment_id != old_enrollment
    assert set(fake.issues) == {NATIVE} and "IssueCreate" not in fake.ops()


# --- 3c. promotion validates the evidence bound to the receipt (t_a548a74f boundary) --------------------------------

def _staged(tmp_path, monkeypatch):
    """A card staged from a STRANGER's issue (not admitted); returns (enrollment, card, bound evidence)."""
    fake = FakeLinear()
    _inject(monkeypatch, fake)
    _board(tmp_path, monkeypatch, creators=[PERSON])
    _native(fake, creator=STRANGER)
    revision = fake.issues[NATIVE]["updatedAt"]
    assert cli("linear-sync")["exit"] == 0
    with contextlib.closing(kb.connect()) as conn:
        enr = kli.Enrollment(cap.enrollment(conn).enrollment_id, ORG, TEAM)
        bound = kli.admission(conn, enr, NATIVE)
    assert bound["creator"] == STRANGER and bound["revision"] == revision
    assert bound["promoted_at"] is None
    return enr, bound["task_id"], bound


def test_admitted_intake_binds_its_evidence_and_records_the_promotion(tmp_path, monkeypatch,
                                                                      all_assignees_spawnable):
    fake = FakeLinear()
    _inject(monkeypatch, fake)
    _board(tmp_path, monkeypatch, creators=[PERSON])
    _native(fake)
    revision = fake.issues[NATIVE]["updatedAt"]
    assert cli("linear-sync")["exit"] == 0
    with contextlib.closing(kb.connect()) as conn:
        enr = kli.Enrollment(cap.enrollment(conn).enrollment_id, ORG, TEAM)
        bound = kli.admission(conn, enr, NATIVE)
        card = bound["task_id"]
        assert (bound["creator"], bound["revision"]) == (PERSON, revision) and bound["promoted_at"]
        kinds = [e.kind for e in kb.list_events(conn, card)]
        assert kinds[0] == "created" and "blocked" in kinds and kinds[-1] == kli.PROMOTED_EVENT   # staged first
        assert kb.get_task(conn, card).status == "triage"


@pytest.mark.parametrize("mutate,why", [
    (lambda conn, card: None, "creator_not_admitted"),
    (lambda conn, card: kb.edit_task(conn, card, title="alpha card edited"), "text_changed"),
    (lambda conn, card: kb.edit_task(conn, card, priority=70), "routing_changed"),
    (lambda conn, card: kb.add_comment(conn, card, "lane-a", "synthetic note"), "events_since_staged"),
    (lambda conn, card: kb.link_tasks(conn, kb.create_task(conn, title="parent card", body=""), card),
     "parent_linked"),
])
def test_promotion_of_a_staged_card_holds_on_missing_or_changed_evidence(tmp_path, monkeypatch,
                                                                         all_assignees_spawnable, mutate, why):
    enr, card, bound = _staged(tmp_path, monkeypatch)
    admitted = frozenset({PERSON}) if why == "creator_not_admitted" else frozenset({STRANGER})
    with contextlib.closing(kb.connect()) as conn:
        mutate(conn, card)
        status = kb.get_task(conn, card).status
        assert kli.promote_staged(conn, enr, NATIVE, admitted=admitted, revision=bound["revision"]) == why
        assert kb.get_task(conn, card).status == status
        assert kli.admission(conn, enr, NATIVE)["promoted_at"] is None


def test_promotion_holds_on_a_new_revision_and_passes_only_on_the_bound_record(tmp_path, monkeypatch,
                                                                               all_assignees_spawnable):
    enr, card, bound = _staged(tmp_path, monkeypatch)
    admitted = frozenset({STRANGER})
    with contextlib.closing(kb.connect()) as conn:
        assert kli.promote_staged(conn, enr, NATIVE, admitted=admitted, revision="2099-01-01T00:00:00.000Z") \
            == "revision_changed"
        assert kli.promote_staged(conn, enr, "3c4d5e6f-7081-4c9d-aebf-2a3b4c5d6e7f", admitted=admitted,
                                  revision=bound["revision"]) == "evidence_missing"
        assert kli.promote_staged(conn, enr, NATIVE, admitted=admitted, revision=bound["revision"]) is None
        assert kb.get_task(conn, card).status == "triage"
        # once only: a second attempt is a no-op, and one promoted event
        assert kli.promote_staged(conn, enr, NATIVE, admitted=admitted, revision=bound["revision"]) is None
        assert [e.kind for e in kb.list_events(conn, card)].count(kli.PROMOTED_EVENT) == 1


# --- 4. exactly once across processes, and across a rebuild --------------------------------------------------------

def test_two_concurrent_processes_mint_one_card(tmp_path, monkeypatch):
    _board(tmp_path, monkeypatch, creators=[PERSON])
    store = tmp_path / "linear.json"
    seed = FakeLinear()
    _native(seed)
    store.write_text(json.dumps({"issues": seed.issues, "_tick": seed._tick}), encoding="utf-8")
    racers = [_child(tmp_path, store, "verb", "linear-sync", wait=False) for _ in range(2)]
    outs = [p.communicate(timeout=300) for p in racers]
    assert [p.returncode for p in racers] == [0, 0], outs
    assert sum(o.count("intake: created") for o, _ in outs) == 1, outs
    with contextlib.closing(kb.connect()) as conn:
        assert _cards(conn) == [card := _candidate(conn)]
        assert kb.get_task(conn, card).status == "triage" and lo.card_state(conn, card) == lo.CONFIRMED
    st = _store(store)
    assert list(st["issues"]) == [NATIVE] and "IssueCreate" not in [op for op, _ in st["requests"]]
    again = _child(tmp_path, store, "verb", "linear-sync")
    assert again.returncode == 0 and "intake: created" not in again.stdout, again.stdout + again.stderr


def test_rebuild_mints_nothing_and_a_fresh_home_recovers_the_same_id(tmp_path, monkeypatch,
                                                                      all_assignees_spawnable):
    fake = RecoveryLinear()
    _inject(monkeypatch, fake)
    _board(tmp_path, monkeypatch, creators=[PERSON])
    _native(fake)
    assert cli("linear-sync")["exit"] == 0
    with contextlib.closing(kb.connect()) as conn:
        card = _candidate(conn)
    board_bytes = kb.kanban_db_path().read_bytes()
    rebuilt = cli("linear-sync", "--rebuild")
    assert rebuilt["exit"] == 0 and "staged=1" in rebuilt["stdout"], rebuilt
    assert kb.kanban_db_path().read_bytes() == board_bytes   # the board itself: no second card, nothing written
    assert cli("linear-sync")["exit"] == 0
    with contextlib.closing(kb.connect()) as conn:
        assert _cards(conn) == [card]

    config = (kb.kanban_home() / "config.yaml").read_bytes()
    fresh = tmp_path / "recovery-home"
    fresh.mkdir()
    (fresh / "config.yaml").write_bytes(config)
    monkeypatch.setenv("HERMES_HOME", str(fresh))
    step = cli("linear-sync", "--rebuild")
    assert step["exit"] == 0 and "staged=1" in step["stdout"], step
    got = json.loads(cli("show", card, "--json")["stdout"])
    assert got["task"]["id"] == card and (got["task"]["title"], got["task"]["body"]) == (TITLE, DESC)


@pytest.mark.parametrize(("local_priority", "provider_bucket", "expected"),
                         [(None, 1, 90), (None, 0, 0), (70, 1, 70)])
def test_native_priority_uses_observed_bucket(tmp_path, monkeypatch, local_priority, provider_bucket, expected):
    fake = FakeLinear()
    _inject(monkeypatch, fake)
    _board(tmp_path, monkeypatch, creators=[PERSON])
    _native(fake)
    fake.issues[NATIVE]["priority"] = 3
    assert cli("linear-sync")["exit"] == 0
    assert cli("linear-sync")["exit"] == 0
    with contextlib.closing(kb.connect()) as conn:
        card = _candidate(conn)
        assert kb.get_task(conn, card).priority == 0
        if local_priority is not None:
            kb.edit_task(conn, card, priority=local_priority)
    fake.person_edit(NATIVE, priority=provider_bucket)
    step = cli("linear-sync")
    with contextlib.closing(kb.connect()) as conn:
        if local_priority is None:
            assert step["exit"] == 0, step
            assert lo.card_state(conn, card) == lo.CONFIRMED
            assert "priority" not in _record(fake)["native_kept"]
        else:
            assert step["exit"] == 3 and "person_edit" in step["stdout"], step
            reason = conn.execute("SELECT reason FROM kanban_linear_out_conflict WHERE key = ?", (card,)).fetchone()
            assert reason[0] == "person_edit priority local=70 linear=1"
        assert kb.get_task(conn, card).priority == expected
    assert fake.issues[NATIVE]["priority"] == provider_bucket and "IssueUpdate" not in fake.ops()


@pytest.mark.parametrize('case', ['denied', 'reenrol', 'text', 'priority', 'person', 'agent', 'reservation'])
def test_operator_native_lifecycle(tmp_path, monkeypatch, case):
    import uuid
    fake = FakeLinear()
    _inject(monkeypatch, fake)
    _board(tmp_path, monkeypatch, creators=[] if case == 'denied' else [PERSON])
    _native(fake)
    if case == 'agent':
        fake.issues[NATIVE]['priority'] = 3
    assert cli('linear-sync')['exit'] == 0
    with contextlib.closing(kb.connect()) as conn:
        card = _candidate(conn)
        if case == 'denied':
            parent = kb.create_task(conn, title='alpha card')
            with kb.write_txn(conn):
                conn.execute("UPDATE tasks SET status='done' WHERE id=?", (parent,))
            kb.link_tasks(conn, parent, card, kind='blocks')
            kb.recompute_ready(conn)
            assert kb.get_task(conn, card).status == 'blocked'
            return
        if case == 'reservation':
            with kb.write_txn(conn):
                conn.execute("UPDATE kanban_linear_out_sent SET remote_id=? WHERE key=?",
                             (str(uuid.UUID(NATIVE, version=5)), card))
                with pytest.raises(kli.IntakeIdentityError):
                    li._bind_native(NATIVE)(conn, 't_00000000')
            return
        if case == 'priority':
            kb.edit_task(conn, card, priority=1)
            assert cli('linear-sync')['exit'] == 0
            kb.edit_task(conn, card, priority=2)
        if case == 'agent':
            kb.edit_task(conn, card, priority=70)
            fake.person_edit(NATIVE, priority=1)
        if case == 'person':
            kb.edit_task(conn, card, title='bravo card')
            fake.person_edit(NATIVE, title='charlie card')
    if case == 'reenrol':
        assert cli('linear-unenrol')['exit'] == 0
    if case == 'text':
        fake.person_edit(NATIVE, description='synthetic record green')
        assert cli('comment', card, '--author', 'lane-a', '--body', 'synthetic comment one')['exit'] == 0
    if case in ('person', 'agent'):
        assert cli('linear-sync')['exit'] == 3
        assert cli('linear-release', card, '--stands', case)['exit'] == 0
    step = cli('linear-sync')
    assert step['exit'] == 0, step
    with contextlib.closing(kb.connect()) as conn:
        assert lo.card_state(conn, card) == lo.CONFIRMED
        if case == 'person':
            assert kb.get_task(conn, card).priority == 0
        if case == 'text':
            assert 'synthetic record green' in kb.get_task(conn, card).body
    if case == 'agent':
        assert fake.issues[NATIVE]['priority'] == 2
    if case == 'priority':
        assert _record(fake)['card']['priority'] == 2


def test_native_mint_pause_holds_cursor_and_retries_both_issues(tmp_path, monkeypatch):
    fake = FakeLinear()
    _inject(monkeypatch, fake)
    _board(tmp_path, monkeypatch, creators=[PERSON])
    _native(fake)
    _native(fake, NATIVE_B)
    assert fake.issues[NATIVE]["updatedAt"] < fake.issues[NATIVE_B]["updatedAt"]
    # t_74e34bfc: the moratorium refuses deny-listed creators only; list every creator to hold this intake.
    monkeypatch.setattr(kb, "mint_moratorium_denied_creators", lambda: ("*",))
    flag = kb.mint_moratorium_flag()
    flag.parent.mkdir(parents=True, exist_ok=True)
    flag.touch()
    step = cli("linear-sync")
    assert step["exit"] == 3 and step["stdout"].count("mint_moratorium") == 2, step
    with contextlib.closing(kb.connect()) as conn:
        assert not _cards(conn)
        assert conn.execute("SELECT cursor FROM linear_in_state").fetchone()[0] is None
    flag.unlink()
    assert cli("linear-sync")["stdout"].count("intake: created") == 2
    assert "intake: created" not in cli("linear-sync")["stdout"]
    with contextlib.closing(kb.connect()) as conn:
        assert _cards(conn) == sorted((_candidate(conn), _candidate(conn, NATIVE_B)))
    assert fake.ops().count("AttachmentCreate") == 2


def test_native_egress_preflight_refuses_real_text_before_mint(tmp_path, monkeypatch):
    fake = FakeLinear()
    _inject(monkeypatch, fake)
    _board(tmp_path, monkeypatch, creators=[PERSON])
    _native(fake, title="Follow up with sales about next year's forecasting")
    _native(fake, NATIVE_B)
    step = cli("linear-sync")
    assert step["exit"] == 3 and f"intake: held issue {NATIVE}: egress:" in step["stdout"], step
    with contextlib.closing(kb.connect()) as conn:
        assert _cards(conn) == [_candidate(conn, NATIVE_B)]
        assert conn.execute("SELECT cursor FROM linear_in_state").fetchone()[0] is None
    assert _record(fake) is None and _record(fake, NATIVE_B)
    assert not {"IssueCreate", "IssueUpdate"} & set(fake.ops())


@pytest.mark.parametrize("size,real_text", [(230, True), (512, True), (201, False)])
def test_a_long_title_a_person_wrote_is_taken_in_on_a_real_text_board_only(tmp_path, monkeypatch, size, real_text):
    fake = FakeLinear()
    _inject(monkeypatch, fake)
    _board(tmp_path, monkeypatch, creators=[PERSON])
    if real_text:
        cfg = kb.kanban_home() / "config.yaml"
        cfg.write_text(cfg.read_text() + '        real_text: {approved_ref: "12345678901234567"}\n')
    title = ("alpha " * 100)[:size - 1] + "7"          # synthetic words: only the length can refuse it
    _native(fake, title=title)
    step = cli("linear-sync")
    with contextlib.closing(kb.connect()) as conn:
        if not real_text:
            assert step["exit"] == 3 and f"held issue {NATIVE}: egress:field_unapproved:title" in step["stdout"], step
            assert _cards(conn) == []
            return
        card = _candidate(conn)
        assert step["exit"] == 0 and _cards(conn) == [card], step
        task = kb.get_task(conn, card)
        assert kli.decode_card(task.title, task.body) == (title, DESC) and lo.card_state(conn, card) == lo.CONFIRMED
    assert fake.issues[NATIVE]["title"] == title


def test_native_egress_checks_a_staged_card_before_late_promotion(tmp_path, monkeypatch):
    fake = FakeLinear()
    _inject(monkeypatch, fake)
    _board(tmp_path, monkeypatch, creators=[])
    cfg = kb.kanban_home() / "config.yaml"
    base = cfg.read_text()
    cfg.write_text(base + '        real_text: {approved_ref: "12345678901234567"}\n')
    _native(fake, title="Follow up with sales about next year's forecasting")
    assert cli("linear-sync")["exit"] == 0
    cfg.write_text(base.replace("intake_creators: []", f"intake_creators: [{PERSON}]"))
    with contextlib.closing(kb.connect()) as conn:
        card = _candidate(conn)
        before = conn.execute("SELECT cursor FROM linear_in_state").fetchone()[0]
    fake.requests.clear()
    step = cli("linear-sync")
    assert step["exit"] == 3 and "egress:field_unapproved:title" in step["stdout"], step
    with contextlib.closing(kb.connect()) as conn:
        assert kb.get_task(conn, card).status == "blocked"
        assert conn.execute("SELECT cursor FROM linear_in_state").fetchone()[0] == before
    assert not {"IssueCreate", "IssueUpdate", "AttachmentCreate"} & set(fake.ops())


def test_native_literal_edits_refresh_metadata_and_rebuild(tmp_path, monkeypatch):
    class FailedRefresh(RecoveryLinear):
        refuse_refresh = False

        def _AttachmentCreate(self, variables):
            if self.refuse_refresh:
                return {"attachmentCreate": None}, "synthetic attachment write failure"
            return super()._AttachmentCreate(variables)

    fake = FailedRefresh()
    _inject(monkeypatch, fake)
    _board(tmp_path, monkeypatch, creators=[PERSON])
    cfg = kb.kanban_home() / "config.yaml"
    cfg.write_text(cfg.read_text() + '        real_text: {approved_ref: "12345678901234567"}\n')
    _native(fake)
    _native(fake, NATIVE_B)
    assert cli("linear-sync")["exit"] == 0
    with contextlib.closing(kb.connect()) as conn:
        card, untouched = _candidate(conn), _candidate(conn, NATIVE_B)
        scope = kli.Enrollment(cap.enrollment(conn).enrollment_id, ORG, TEAM)
    event = kli.IssueCreated(ORG, TEAM, NATIVE, "a literal title", "a literal description")
    title, body = kli._title(event), kli._body(scope, event, NATIVE)
    fake.person_edit(NATIVE, title=title, description=body)
    fake.refuse_refresh = True
    pending = cli("linear-sync")
    assert pending["exit"] == 3 and "pending" in pending["stdout"], pending
    with contextlib.closing(kb.connect()) as conn:
        assert lo.card_state(conn, card) == lo.PENDING
        assert lo.Gate(None).claim_refusal(conn, card) == lo.REFUSE_PENDING
    assert _record(fake)["card"]["title"] == TITLE
    fake.refuse_refresh = False
    step = cli("linear-sync")
    assert step["exit"] == 0, step
    with contextlib.closing(kb.connect()) as conn:
        task = kb.get_task(conn, card)
        assert (task.title, lo.split_body(task.body)[1]) == (title, body)
        assert lo.card_state(conn, card) == lo.CONFIRMED
    record = _record(fake)["card"]
    assert (record["title"], record["src"]) == (title, body)
    assert (fake.issues[NATIVE]["title"], fake.issues[NATIVE]["description"]) == (title, body)
    assert not {"IssueCreate", "IssueUpdate"} & set(fake.ops())
    fresh = tmp_path / "recovery-home"
    fresh.mkdir()
    (fresh / "config.yaml").write_bytes(cfg.read_bytes())
    monkeypatch.setenv("HERMES_HOME", str(fresh))
    step = cli("linear-sync", "--rebuild")
    assert step["exit"] == 0 and "staged=2" in step["stdout"], step
    for tid, expected in ((card, (title, body)), (untouched, (TITLE, DESC))):
        task = json.loads(cli("show", tid, "--json")["stdout"])["task"]
        assert (task["title"], task["body"]) == expected


def test_recovery_still_refuses_a_record_on_a_persons_issue_that_names_no_native_claim(
        tmp_path, monkeypatch, all_assignees_spawnable):
    """The relaxed provenance check is the record's own ``native`` claim for THIS issue, not any person's issue."""
    fake = RecoveryLinear()
    _inject(monkeypatch, fake)
    _board(tmp_path, monkeypatch, creators=[PERSON])
    _native(fake)
    assert cli("linear-sync")["exit"] == 0
    att = next(iter(fake.issues[NATIVE]["attachments"].values()))
    att["metadata"]["native"] = NATIVE_B
    step = cli("linear-sync", "--rebuild")
    assert step["exit"] == 3 and "ambiguous attachment provenance" in step["stderr"], step
