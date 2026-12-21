"""t_b4f6da79 (Ace Q6 A): a verified human's native Linear issue becomes one unassigned triage card while the mint
moratorium refuses ``linear-intake``, only on a board whose owner approved ``moratorium_intake`` pinned to its
workspace/team/namespace/board and one creator. Offline: the recorded GraphQL fake, synthetic ids and text only."""
from __future__ import annotations

import contextlib
import json
import sys
import threading

import pytest

from hermes_cli import kanban_backend_setting as kbs
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_capture as cap
from hermes_cli import kanban_linear_intake as kli
from tests.hermes_cli.test_kanban_linear_native_intake import (NATIVE, NATIVE_B, STRANGER, _board, _candidate,
                                                             _cards, _native)
from tests.hermes_cli.test_kanban_linear_transport import FakeLinear, NS, ORG, PERSON, TEAM
from tests.hermes_cli.test_kanban_linear_w5 import _inject, cli

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="fcntl board sync lock")

HUMAN = {"app": False, "active": True}
VERIFIED = "creator { id app active }"


class UserFake(FakeLinear):
    """FakeLinear whose issue node answers ``creator { id app active }`` only when the query asks for it."""

    def post(self, url, body, headers, timeout):
        self._query = json.loads(body).get("query") or ""
        return super().post(url, body, headers, timeout)

    def _node(self, i: dict) -> dict:
        node = super()._node(i)
        if VERIFIED in getattr(self, "_query", "") and "user" in i:
            node["creator"].update(i["user"])
        return node


def _approval(**over) -> dict:
    return {"workspace_id": ORG, "team_id": TEAM, "namespace": NS, "board": "default", "creator": PERSON} | over


def _setup(tmp_path, monkeypatch, *, approval=None, creators=(PERSON,), deny=True, flag=True):
    fake = UserFake()
    _inject(monkeypatch, fake)
    _board(tmp_path, monkeypatch, creators=list(creators))
    cfg = kb.kanban_home() / "config.yaml"
    text = cfg.read_text(encoding="utf-8")
    if approval is not None:
        text += f"        moratorium_intake: {json.dumps(approval)}\n"
    if deny:
        text += "  mint_moratorium:\n    denied_creators: [linear-intake]\n"
    cfg.write_text(text, encoding="utf-8")
    if flag:
        kb.mint_moratorium_flag().parent.mkdir(parents=True, exist_ok=True)
        kb.mint_moratorium_flag().write_text("synthetic\n")
    return fake


def _person(fake, iid=NATIVE, creator=PERSON, user=HUMAN, **kw):
    _native(fake, iid=iid, creator=creator, **kw)
    if user is not None:
        fake.issues[iid]["user"] = dict(user)


def _cursor(conn):
    return conn.execute("SELECT cursor FROM linear_in_state WHERE singleton = 1").fetchone()[0]


def _receipts(conn, card) -> int:
    return conn.execute("SELECT COUNT(*) FROM linear_intake_receipts WHERE task_id = ?", (card,)).fetchone()[0]


# --- the approved path ---------------------------------------------------------------------------------------------

def test_verified_human_issue_is_one_unassigned_triage_card_under_the_moratorium(
        tmp_path, monkeypatch, all_assignees_spawnable):
    fake = _setup(tmp_path, monkeypatch, approval=_approval())
    assert kb.mint_moratorium_denied_creators() == (kli.MINTER,)
    _person(fake)
    step = cli("linear-sync")
    assert step["exit"] == 0, step
    assert fake.issue_queries and all(VERIFIED in q for q in fake.issue_queries)
    with contextlib.closing(kb.connect()) as conn:
        assert _cards(conn) == [card := _candidate(conn)]
        task = kb.get_task(conn, card)
        assert (task.status, task.assignee, task.created_by) == ("triage", None, kli.MINTER)
        assert _receipts(conn, card) == 1
        assert conn.execute("SELECT COUNT(*) FROM task_runs WHERE task_id = ?", (card,)).fetchone()[0] == 0
        scoped = [e.payload for e in kb.list_events(conn, card) if e.kind == "moratorium_scoped"]
        assert scoped == [{"created_by": kli.MINTER, "scope": {
            "enrollment_id": cap.enrollment(conn).enrollment_id, "workspace_id": ORG, "team_id": TEAM,
            "issue_id": NATIVE, "creator": PERSON}}]
        assert not [e for e in kb.list_events(conn, card) if e.kind == "moratorium_forced"]
        assert kb.claim_task(conn, card) is None   # triage, unassigned: nothing runs it
    for _ in range(2):   # replay: same issue, new syncs, nothing minted
        again = cli("linear-sync")
        assert again["exit"] == 0 and "intake: created" not in again["stdout"], again
    with contextlib.closing(kb.connect()) as conn:
        assert _cards(conn) == [card] and _receipts(conn, card) == 1
        assert conn.execute("SELECT COUNT(*) FROM task_runs").fetchone()[0] == 0


def test_without_the_moratorium_flag_the_approved_board_is_plain_native_intake(
        tmp_path, monkeypatch, all_assignees_spawnable):
    fake = _setup(tmp_path, monkeypatch, approval=_approval(), flag=False)
    _person(fake)
    assert cli("linear-sync")["exit"] == 0
    with contextlib.closing(kb.connect()) as conn:
        card = _candidate(conn)
        assert kb.get_task(conn, card).status == "triage"
        assert not [e for e in kb.list_events(conn, card) if e.kind == "moratorium_scoped"]


# --- switch off / on: non-opted behaviour unchanged, same id after the switch -----------------------------------

def test_switch_off_holds_as_before_and_switching_on_mints_the_same_id(tmp_path, monkeypatch, all_assignees_spawnable):
    fake = _setup(tmp_path, monkeypatch, approval=None)
    _person(fake)
    step = cli("linear-sync")
    assert step["exit"] == 3 and "intake: held issue %s: mint_moratorium" % NATIVE in step["stdout"], step
    assert not any(VERIFIED in q for q in fake.issue_queries)   # a non-opted board's request is unchanged
    with contextlib.closing(kb.connect()) as conn:
        assert _cards(conn) == [] and _cursor(conn) is None     # held, not consumed (pre-existing behaviour)
        assert kbs.linear_enrollment("default").get(kbs.MORATORIUM_INTAKE_KEY) is None
    cfg = kb.kanban_home() / "config.yaml"
    cfg.write_text(cfg.read_text(encoding="utf-8").replace(
        "  mint_moratorium:", f"        moratorium_intake: {json.dumps(_approval())}\n  mint_moratorium:"),
        encoding="utf-8")
    assert cli("linear-sync")["exit"] == 0
    with contextlib.closing(kb.connect()) as conn:
        assert _cards(conn) == [card := _candidate(conn)] and kb.get_task(conn, card).status == "triage"


# --- refusals never stall the valid issue on the same delivery ---------------------------------------------------

@pytest.mark.parametrize("creator,user,why", [
    (PERSON, {"app": True, "active": True}, "creator_app"),
    (PERSON, {"active": True}, "creator_app_unproven"),
    (PERSON, {"app": False}, "creator_active_unproven"),
    (PERSON, {"app": False, "active": False}, "creator_inactive"),
    (PERSON, {"app": "false", "active": "true"}, "creator_app_unproven"),   # never truthiness
    (PERSON, {"app": 0, "active": 1}, "creator_app_unproven"),
    (PERSON, None, "creator_app_unproven"),
    (STRANGER, HUMAN, "creator_not_pinned"),
])
def test_unverified_issue_is_refused_and_consumed_without_starving_the_valid_one(
        tmp_path, monkeypatch, all_assignees_spawnable, creator, user, why):
    fake = _setup(tmp_path, monkeypatch, approval=_approval())
    _person(fake, iid=NATIVE_B, creator=creator, user=user, title="bravo synthetic")
    _person(fake)
    step = cli("linear-sync")
    assert step["exit"] == 0, step
    with contextlib.closing(kb.connect()) as conn:
        assert _cards(conn) == [card := _candidate(conn)] and kb.get_task(conn, card).status == "triage"
        assert _candidate(conn, NATIVE_B) not in _cards(conn)
        assert _cursor(conn) is not None   # consumed: the cursor moved past the page
    from hermes_cli import kanban_linear_in as li
    enr = li.InEnrollment("ns", "e", kli.Enrollment("e", ORG, TEAM), intake_creators=frozenset({PERSON}),
                          moratorium_creator=PERSON)
    it = li.RemoteIssue(NATIVE_B, ORG, TEAM, "2026-12-21T00:00:00.000Z", "x", creator=creator,
                        creator_app=(user or {}).get("app") if isinstance((user or {}).get("app"), bool) else None,
                        creator_active=(user or {}).get("active")
                        if isinstance((user or {}).get("active"), bool) else None)
    assert li._verified_human(enr, it) is None and li._human_refusal(enr, it) == why


def test_ordinary_automation_and_a_bare_minter_stay_refused(tmp_path, monkeypatch, all_assignees_spawnable):
    _setup(tmp_path, monkeypatch, approval=_approval(), deny=False)
    kb.mint_moratorium_flag().parent.mkdir(parents=True, exist_ok=True)
    scope = {"creator": PERSON}
    with contextlib.closing(kb.connect()) as conn:
        with pytest.raises(kb.MintMoratoriumError):   # a default-listed mass filer: the scope is not for it
            kb.create_task(conn, title="x", created_by="pager-owner-card", _moratorium_scope=scope,
                           _fixed_id=kb._FixedTaskId("t_0badc0de"))
    cfg = kb.kanban_home() / "config.yaml"
    cfg.write_text(cfg.read_text(encoding="utf-8") + "  mint_moratorium:\n    denied_creators: [linear-intake]\n",
                   encoding="utf-8")
    with contextlib.closing(kb.connect()) as conn:
        with pytest.raises(kb.MintMoratoriumError):   # linear-intake with no scope: no global exception
            kb.create_task(conn, title="y", created_by=kli.MINTER)
        with pytest.raises(kb.MintMoratoriumError):   # a scope without the intake's fixed id is not honoured
            kb.create_task(conn, title="z", created_by=kli.MINTER, _moratorium_scope=scope)
        assert _cards(conn) == []


# --- approval shape: pinned, separate, default off ---------------------------------------------------------------

def _entry(**over):
    return {"namespace": NS, "team_id": TEAM, "workspace_id": ORG, "intake_creators": [PERSON],
            "intake_scope": kbs.DEDICATED_TEAM, "moratorium_intake": _approval()} | over


@pytest.mark.parametrize("entry", [
    _entry(moratorium_intake=None),
    _entry(moratorium_intake=True),
    _entry(moratorium_intake=_approval(board="other")),
    _entry(moratorium_intake=_approval(team_id="team-other")),
    _entry(moratorium_intake=_approval(workspace_id="org-other")),
    _entry(moratorium_intake=_approval(namespace="ns-other")),
    _entry(moratorium_intake=_approval(creator=STRANGER)),
    _entry(moratorium_intake=_approval(extra="x")),
    _entry(moratorium_intake={k: v for k, v in _approval().items() if k != "creator"}),
    _entry(intake_creators=[PERSON, STRANGER]),   # single creator only
    _entry(intake_scope=None),                    # team not proven dedicated
])
def test_approval_is_refused_unless_pinned_exactly(entry):
    section = {"linear": {"boards": {"default": entry}}}
    assert kbs.moratorium_intake_creator("default", entry, section) is None
    assert kbs.MORATORIUM_INTAKE_KEY not in (kbs._linear_entry(section, "default") or {})


def test_shared_team_refuses_the_approval_and_checkpoint_key_is_compatible():
    entry = _entry(recovery_checkpoint=True) if kbs.CHECKPOINT_KEY == "recovery_checkpoint" else _entry(
        **{kbs.CHECKPOINT_KEY: True})
    section = {"linear": {"boards": {"default": entry}}}
    assert kbs.moratorium_intake_creator("default", entry, section) == PERSON
    got = kbs._linear_entry(section, "default")
    assert got[kbs.MORATORIUM_INTAKE_KEY] == PERSON and got[kbs.CHECKPOINT_KEY] is True
    shared = {"linear": {"boards": {"default": entry, "other": {"team_id": TEAM}}}}
    assert kbs.moratorium_intake_creator("default", entry, shared) is None


# --- rollback, restart, concurrency -------------------------------------------------------------------------------

def test_failure_inside_the_mint_rolls_back_and_a_restart_mints_the_same_id(
        tmp_path, monkeypatch, all_assignees_spawnable):
    fake = _setup(tmp_path, monkeypatch, approval=_approval())
    _person(fake)
    real = kli._insert_receipt
    monkeypatch.setattr(kli, "_insert_receipt", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("synthetic")))
    assert cli("linear-sync")["exit"] in (0, 3)
    with contextlib.closing(kb.connect()) as conn:
        assert _cards(conn) == [] and _cursor(conn) is None   # nothing consumed: retried next sync
        assert not conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'linear_intake_receipts'").fetchone() or \
            conn.execute("SELECT COUNT(*) FROM linear_intake_receipts").fetchone()[0] == 0
    monkeypatch.setattr(kli, "_insert_receipt", real)
    assert cli("linear-sync")["exit"] == 0
    with contextlib.closing(kb.connect()) as conn:
        assert _cards(conn) == [card := _candidate(conn)] and kb.get_task(conn, card).status == "triage"
        assert _receipts(conn, card) == 1


def test_concurrent_replay_mints_one_card(tmp_path, monkeypatch, all_assignees_spawnable):
    _setup(tmp_path, monkeypatch, approval=_approval())
    enr = kli.Enrollment("enr-synthetic", ORG, TEAM)
    event = kli.IssueCreated(workspace_id=ORG, team_id=TEAM, issue_id=NATIVE, title="t", description="d")
    gate, results, errors = threading.Barrier(2), [], []

    def go():
        try:
            with contextlib.closing(kb.connect()) as c:
                gate.wait()
                results.append(kli.intake_issue(
                    c, enr, event, evidence=kli.Evidence(PERSON, "2026-12-21T00:00:00.000Z"),
                    admitted=frozenset({PERSON}), moratorium_human=PERSON).outcome)
        except Exception as exc:   # surfaced below
            errors.append(exc)

    threads = [threading.Thread(target=go) for _ in range(2)]
    [t.start() for t in threads]
    [t.join(60) for t in threads]
    assert errors == [] and sorted(results) == [kli.CREATED, kli.EXISTING]
    with contextlib.closing(kb.connect()) as conn:
        card = kli.candidate_task_id(enr, NATIVE)
        assert _cards(conn) == [card] and kb.get_task(conn, card).status == "triage"
        assert _receipts(conn, card) == 1
