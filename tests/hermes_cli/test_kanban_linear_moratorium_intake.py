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
from tests.hermes_cli.test_kanban_linear_cli_recovery import RecoveryLinear
from tests.hermes_cli.test_kanban_linear_native_intake import (NATIVE, NATIVE_B, STRANGER, _board, _candidate,
                                                             _cards, _native)
from tests.hermes_cli.test_kanban_linear_transport import FakeLinear, NS, ORG, PERSON, TEAM
from tests.hermes_cli.test_kanban_linear_w5 import _inject, cli

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="fcntl board sync lock")

HUMAN = {"app": False, "active": True}
VERIFIED = "creator { id app active }"


class UserFake(RecoveryLinear):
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


def _setup(tmp_path, monkeypatch, *, approval=None, creators=(PERSON,), deny=True, flag=True, extra=""):
    fake = UserFake()
    _inject(monkeypatch, fake)
    _board(tmp_path, monkeypatch, creators=list(creators))
    cfg = kb.kanban_home() / "config.yaml"
    text = cfg.read_text(encoding="utf-8")
    if approval is not None:
        text += f"        moratorium_intake: {json.dumps(approval)}\n"
    text += extra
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
        assert task.no_worker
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
@pytest.mark.parametrize("deny", [True, False], ids=["deny-linear-intake", "default-deny-list"])
def test_unverified_issue_is_refused_and_consumed_without_starving_the_valid_one(
        tmp_path, monkeypatch, all_assignees_spawnable, creator, user, why, deny):
    fake = _setup(tmp_path, monkeypatch, approval=_approval(), deny=deny)
    assert (kli.MINTER in kb.mint_moratorium_denied_creators()) is deny
    _person(fake, iid=NATIVE_B, creator=creator, user=user, title="bravo synthetic")
    _person(fake)
    step = cli("linear-sync")
    assert step["exit"] == 0, step
    assert "intake=1 " in step["stdout"] and "rejected=1 " in step["stdout"], step   # refused before any mint
    with contextlib.closing(kb.connect()) as conn:
        assert _cards(conn) == [card := _candidate(conn)] and kb.get_task(conn, card).status == "triage"
        assert conn.execute("SELECT COUNT(*) FROM linear_intake_receipts").fetchone()[0] == 1
        assert _cursor(conn) is not None   # consumed: the cursor moved past the page
    assert cli("linear-sync")["exit"] == 0
    with contextlib.closing(kb.connect()) as conn:   # replay: still one card, still nothing for the refused issue
        assert _cards(conn) == [card] and conn.execute("SELECT COUNT(*) FROM task_runs").fetchone()[0] == 0
    from hermes_cli import kanban_linear_in as li
    enr = li.InEnrollment("ns", "e", kli.Enrollment("e", ORG, TEAM), intake_creators=frozenset({PERSON}),
                          moratorium_creator=PERSON)
    app, active = ((user or {}).get(k) for k in ("app", "active"))
    it = li.RemoteIssue(NATIVE_B, ORG, TEAM, "2026-12-21T00:00:00.000Z", "x", creator=creator,
                        creator_app=app if isinstance(app, bool) else None,
                        creator_active=active if isinstance(active, bool) else None,
                        verified_human=kli._provider_human(creator, NATIVE_B, app, active))
    assert li._verified_human(enr, it, NATIVE_B) is None and li._human_refusal(enr, it, NATIVE_B) == why


def test_ordinary_automation_and_a_bare_minter_stay_refused(tmp_path, monkeypatch, all_assignees_spawnable):
    _setup(tmp_path, monkeypatch, approval=_approval())
    fixed = kb._FixedTaskId("t_0badc0de")
    with contextlib.closing(kb.connect()) as conn:
        with pytest.raises(kb.MintMoratoriumError):   # linear-intake with no grant: no global exception
            kb.create_task(conn, title="y", created_by=kli.MINTER)
        with pytest.raises(TypeError):                # the old caller-supplied scope is gone
            kb.create_task(conn, title="z", created_by=kli.MINTER, _fixed_id=fixed,
                           _moratorium_scope={"creator": PERSON})
        for fake_grant in ({"creator": PERSON}, PERSON, "moratorium_scoped", object(),
                           kli._NativeGrant(("e", ORG, TEAM, NATIVE), "t_0badc0de", PERSON, object())):
            with pytest.raises(kb.MintMoratoriumError):   # a label, dict, string or unsealed grant authorizes nothing
                kb.create_task(conn, title="w", created_by=kli.MINTER, assignee=None,
                               initial_status=kli.STAGED_STATUS, _fixed_id=fixed, _native_intake_grant=fake_grant)
        assert _cards(conn) == []


def _intake(conn, human, *, pinned=PERSON, creator=PERSON, iid=NATIVE):
    return kli.intake_issue(
        conn, kli.Enrollment("enr-synthetic", ORG, TEAM),
        kli.IssueCreated(workspace_id=ORG, team_id=TEAM, issue_id=iid, title="t", description="d"),
        evidence=kli.Evidence(creator, "2026-12-21T00:00:00.000Z"), admitted=frozenset({PERSON}),
        human=human, pinned=pinned)


@pytest.mark.parametrize("human,pinned", [
    (PERSON, PERSON),                                          # a matching creator string
    ({"user_id": PERSON, "issue_id": NATIVE}, PERSON),         # a raw dictionary
    (kli.VerifiedHuman(PERSON, NATIVE, object()), PERSON),     # a lookalike with a forged seal
    ("sealed-other-issue", PERSON),                            # sealed evidence, but for another issue
    ("sealed", STRANGER),                                      # sealed evidence, but not the pinned creator
    ("sealed", None),                                          # sealed evidence on a board with no approval
])
def test_caller_supplied_evidence_cannot_authorize_a_mint(tmp_path, monkeypatch, all_assignees_spawnable,
                                                          human, pinned):
    _setup(tmp_path, monkeypatch, approval=_approval())
    human = {"sealed": kli._provider_human(PERSON, NATIVE, False, True),
             "sealed-other-issue": kli._provider_human(PERSON, NATIVE_B, False, True)}.get(human, human) \
        if isinstance(human, str) else human
    with contextlib.closing(kb.connect()) as conn:
        with pytest.raises(kb.MintMoratoriumError):
            _intake(conn, human, pinned=pinned)
        assert _cards(conn) == []
        assert not conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'linear_intake_receipts'").fetchone() or \
            conn.execute("SELECT COUNT(*) FROM linear_intake_receipts").fetchone()[0] == 0
        # Even valid provider evidence cannot grant an exemption on an unenrolled file.
        with pytest.raises(kb.MintMoratoriumError):
            _intake(conn, kli._provider_human(PERSON, NATIVE, False, True))
        assert not _cards(conn)


def test_grant_is_single_use_and_bound_to_the_staged_unassigned_candidate(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch, approval=_approval())
    assert cli("linear-sync")["exit"] == 0
    with contextlib.closing(kb.connect()) as c:
        key = (cap.enrollment(c).enrollment_id, ORG, TEAM, NATIVE)
    cand = kli.candidate_task_id(kli.Enrollment(*key[:3]), NATIVE)
    ok = dict(created_by=kli.MINTER, fixed_id=cand, assignee=None, initial_status=kli.STAGED_STATUS, parents=())
    with contextlib.closing(kb.connect()) as conn:
        with kb.write_txn(conn):
            for bad in (dict(created_by="pager-owner-card"), dict(fixed_id="t_0badc0de"), dict(assignee="coder"),
                        dict(initial_status="ready"), dict(parents=("t_00000001",))):
                assert kli._grant_scope(conn, kli._NativeGrant(key, cand, PERSON, kli._SEAL, conn), **(ok | bad)) is None
            with contextlib.closing(kb.connect()) as other:
                assert kli._grant_scope(conn, kli._NativeGrant(key, cand, PERSON, kli._SEAL, other), **ok) is None
            grant = kli._NativeGrant(key, cand, PERSON, kli._SEAL, conn)
            assert kli._grant_scope(conn, grant, **ok)["creator"] == PERSON
            assert kli._grant_scope(conn, grant, **ok) is None   # consumed
        assert kli._grant_scope(conn, kli._NativeGrant(key, cand, PERSON, kli._SEAL, conn), **ok) is None   # no txn


def test_restored_or_unsealed_issue_fields_are_not_evidence():
    from hermes_cli import kanban_linear_in as li
    enr = li.InEnrollment("ns", "e", kli.Enrollment("e", ORG, TEAM), intake_creators=frozenset({PERSON}),
                          moratorium_creator=PERSON)
    it = li.RemoteIssue(NATIVE, ORG, TEAM, "2026-12-21T00:00:00.000Z", "x", creator=PERSON,
                        creator_app=False, creator_active=True)   # app/active as a restored record might carry them
    assert li._verified_human(enr, it, NATIVE) is None and li._human_refusal(enr, it, NATIVE) == "creator_unsealed"


def test_non_opted_board_under_the_default_deny_list_is_unchanged(tmp_path, monkeypatch, all_assignees_spawnable):
    fake = _setup(tmp_path, monkeypatch, approval=None, deny=False)
    _person(fake, iid=NATIVE_B, creator=STRANGER, title="bravo synthetic")
    _person(fake)
    assert cli("linear-sync")["exit"] == 0
    assert not any(VERIFIED in q for q in fake.issue_queries)
    with contextlib.closing(kb.connect()) as conn:   # pre-existing #1173 behaviour: listed creator triage,
        assert kb.get_task(conn, _candidate(conn)).status == "triage"   # stranger staged blocked
        assert kb.get_task(conn, _candidate(conn, NATIVE_B)).status == kli.STAGED_STATUS
        legacy = _candidate(conn)
    from hermes_cli import kanban_decompose as decomp
    assert legacy in decomp.list_triage_ids(board="default")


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
    assert kbs._linear_entry(section, "default") is None
    with pytest.raises(ValueError, match="moratorium_intake"):
        kbs._linear_entry(section, "default", strict=True)


def test_bad_pin_never_falls_back_to_ordinary_intake(tmp_path, monkeypatch, all_assignees_spawnable):
    fake = _setup(tmp_path, monkeypatch, approval=_approval(board="other"), deny=False)
    _person(fake)
    assert cli("linear-sync")["exit"] != 0
    with contextlib.closing(kb.connect()) as conn:
        assert not _cards(conn)


def test_denied_text_does_not_pin_checkpoint(tmp_path, monkeypatch, all_assignees_spawnable):
    fake = _setup(tmp_path, monkeypatch, approval=_approval(), deny=False,
                  extra="        recovery_checkpoint: true\n")
    _person(fake, iid=NATIVE_B, creator=STRANGER, description="origin: synthetic")
    _person(fake)
    step = cli("linear-sync")
    assert step["exit"] == 0 and "checkpoint: confirmed" in step["stdout"], step
    with contextlib.closing(kb.connect()) as conn:
        assert _cursor(conn) and _cards(conn) == [_candidate(conn)]


def test_unbound_record_never_mints(tmp_path, monkeypatch, all_assignees_spawnable):
    from hermes_cli import kanban_linear_in as li
    _setup(tmp_path, monkeypatch, approval=_approval(), deny=False)
    assert cli("linear-sync")["exit"] == 0
    with contextlib.closing(kb.connect()) as conn:
        eid = cap.enrollment(conn).enrollment_id
        enr = li.InEnrollment(NS, eid, kli.Enrollment(eid, ORG, TEAM), frozenset({PERSON}), moratorium_creator=PERSON)
        it = li.RemoteIssue(NATIVE, ORG, TEAM, "2026-12-21T00:00:00.000Z", STRANGER,
                            task_id="t_00000001", title="synthetic", creator=STRANGER)
        report = li.PollReport()
        li._apply_issue(conn, enr, it, report)
        assert not _cards(conn) and report.rejected


def test_verified_triage_not_in_automatic_sweep(tmp_path, monkeypatch, all_assignees_spawnable):
    from hermes_cli import kanban_decompose as decomp
    fake = _setup(tmp_path, monkeypatch, approval=_approval(), deny=False)
    _person(fake)
    assert cli("linear-sync")["exit"] == 0
    with contextlib.closing(kb.connect()) as conn:
        tid = _candidate(conn)
        assert kb.get_task(conn, tid).status == "triage"
    assert tid not in decomp.list_triage_ids(board="default")


@pytest.mark.parametrize("enrolled", [False, True])
def test_preview_on_either_board(tmp_path, monkeypatch, all_assignees_spawnable, enrolled):
    fake = _setup(tmp_path, monkeypatch, approval=_approval())
    if enrolled:
        assert cli("linear-sync")["exit"] == 0
    _person(fake)
    preview = cli("linear-sync", "--dry-run")
    assert preview["exit"] == 0 and "intake: created" in preview["stdout"], preview
    with contextlib.closing(kb.connect()) as conn:
        assert not _cards(conn)
    assert cli("linear-sync")["exit"] == 0


def test_native_marker_needs_local_binding(tmp_path, monkeypatch, all_assignees_spawnable):
    from hermes_cli import kanban_linear_transport as lt
    fake = _setup(tmp_path, monkeypatch, approval=_approval())
    assert cli("linear-sync")["exit"] == 0
    with contextlib.closing(kb.connect()) as conn:
        tid = kb.create_task(conn, title="synthetic", created_by="ace")
        tr = lt.LinearTransport(conn, TEAM, NS, lambda: "test", ORG, post=fake.post, verify_creator=True)
        _person(fake)
        node = fake._node(fake.issues[NATIVE])
        node["attachments"]["nodes"] = [{"url": tr._url(tid), "metadata": {
            "schema": lt.SCHEMA, "native": NATIVE, "task_id": tid}}]
        assert tr._remote(node) is None


def test_unenrol_carries_bound_only_policy(tmp_path, monkeypatch, all_assignees_spawnable):
    from hermes_cli import kanban_linear_in as li
    _setup(tmp_path, monkeypatch, approval=_approval(), deny=False)
    assert cli("linear-sync")["exit"] == 0
    original = li._run
    seen = []
    def observe(conn, enrollment, transport, rebuild):
        seen.append(enrollment.moratorium_creator)
        return original(conn, enrollment, transport, rebuild)
    monkeypatch.setattr(li, "_run", observe)
    assert cli("linear-unenrol")["exit"] == 0
    assert seen == [PERSON]


def test_shared_team_refuses_the_approval():
    entry = _entry(**{kbs.CHECKPOINT_KEY: True})
    section = {"linear": {"boards": {"default": entry}}}
    assert kbs.moratorium_intake_creator("default", entry, section) == PERSON
    shared = {"linear": {"boards": {"default": entry, "other": {"team_id": TEAM}}}}
    assert kbs.moratorium_intake_creator("default", entry, shared) is None
    normalized = kbs._linear_entry(shared, "default", strict=True)
    assert normalized["namespace"] == NS and kbs.INTAKE_KEY not in normalized


def test_checkpoint_enabled_sync_replay_and_fresh_recovery(tmp_path, monkeypatch, all_assignees_spawnable):
    """A real checkpoint-enabled board: sync, replay, then a cold ``--rebuild`` from the provider and the witness."""
    import sqlite3
    from hermes_cli import kanban_linear_checkpoint as cp, kanban_linear_recovery as recovery
    from tests.hermes_cli.test_kanban_linear_checkpoint import cold
    fake = _setup(tmp_path, monkeypatch, approval=_approval(),
                  extra=f"        {kbs.CHECKPOINT_KEY}: true\n        send: deferred\n")
    _person(fake)
    first = cli("linear-sync")
    assert first["exit"] == 0 and "checkpoint: confirmed" in first["stdout"], first
    for _ in range(2):
        again = cli("linear-sync")
        assert again["exit"] == 0 and "checkpoint: confirmed" in again["stdout"], again
        assert "intake: created" not in again["stdout"], again
    with contextlib.closing(kb.connect()) as conn:
        assert _cards(conn) == [card := _candidate(conn)]
        assert kb.get_task(conn, card).status == "triage" and _receipts(conn, card) == 1
        assert conn.execute("SELECT COUNT(*) FROM task_runs").fetchone()[0] == 0
    assert cp.read(cp._path(kb.kanban_db_path().resolve()))["state"] == "clean"
    cold(tmp_path, monkeypatch)
    rec = cli("linear-sync", "--rebuild")
    assert rec["exit"] == 0, rec
    assert "completeness=matched-to-checkpoint" in rec["stdout"] and "not dispatchable" in rec["stdout"], rec
    assert "staged=1 " in rec["stdout"], rec
    cache = recovery.location("default")[0]
    with contextlib.closing(sqlite3.connect(f"file:{cache}?mode=ro", uri=True)) as staged:
        rows = staged.execute("SELECT task_id, issue_id, status, assignee, execution_permitted"
                              " FROM linear_stage_cards").fetchall()
        assert rows == [(card, NATIVE, kli.STAGED_STATUS, None, 0)]   # same id, staged, unassigned, not executable
        details = json.loads(staged.execute("SELECT details FROM linear_stage_recovery WHERE task_id = ?",
                                            (card,)).fetchone()[0])
        assert details["record_status"] == "triage"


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
    assert cli("linear-sync")["exit"] == 0
    with contextlib.closing(kb.connect()) as c:
        enr = kli.Enrollment(cap.enrollment(c).enrollment_id, ORG, TEAM)
    event = kli.IssueCreated(workspace_id=ORG, team_id=TEAM, issue_id=NATIVE, title="t", description="d")
    gate, results, errors = threading.Barrier(2), [], []

    def go():
        try:
            with contextlib.closing(kb.connect()) as c:
                gate.wait()
                results.append(kli.intake_issue(
                    c, enr, event, evidence=kli.Evidence(PERSON, "2026-12-21T00:00:00.000Z"),
                    admitted=frozenset({PERSON}), human=kli._provider_human(PERSON, NATIVE, False, True),
                    pinned=PERSON).outcome)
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
