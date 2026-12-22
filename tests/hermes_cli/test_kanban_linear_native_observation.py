"""t_e97fdbfa: ``LinearTransport.observe_native``, one fresh typed read of a Linear issue's native state and its
incoming native ``blocks`` relations, for use right before a claim. Transport observation only: no decision, no DB.

Offline: the recorded fake of test_kanban_linear_transport, extended with the one new operation. Synthetic ids, no
network, no credentials, ``conn=None`` (the transport holds no SQLite connection).
"""
from __future__ import annotations

import copy
import json
import uuid

import pytest

from hermes_cli import kanban_linear_transport as lt
from tests.hermes_cli.test_kanban_linear_transport import ORG, OTHER_TEAM, TEAM, FakeLinear

ISSUE = str(uuid.UUID(int=0xA1, version=4))
BLOCKER = str(uuid.UUID(int=0xB1, version=4))
BLOCKER2 = str(uuid.UUID(int=0xB2, version=4))
DOWNSTREAM = str(uuid.UUID(int=0xD1, version=4))
PEER = str(uuid.UUID(int=0xC1, version=4))


def _ref(iid, team=TEAM):
    return {"id": iid, "team": {"id": team}}


def _rel(rid, typ, src, dst=ISSUE, *, src_team=TEAM, dst_team=TEAM):
    return {"id": rid, "type": typ, "issue": _ref(src, src_team) if src else None,
            "relatedIssue": _ref(dst, dst_team) if dst else None}


def _issue(nodes=(), *, state=("state-ready", "Ready"), team=TEAM, archived=None, more=False, iid=ISSUE):
    return {"id": iid, "archivedAt": archived, "team": {"id": team} if team else None,
            "state": {"id": state[0], "name": state[1]} if state else None,
            # updatedAt is held by the fake for the "unchanged updatedAt" case; the query never selects it
            "updatedAt": "2026-12-20T10:00:00.000Z",
            "inverseRelations": {"nodes": list(nodes), "pageInfo": {"hasNextPage": more}}}


class NativeFake(FakeLinear):
    """FakeLinear plus ``IssueNativeObservation``: ``native[id]`` is the issue node (or None), ``native_errors[id]``
    the GraphQL error text sent alongside it. Every query text is kept in ``queries``."""

    def __init__(self) -> None:
        super().__init__()
        self.native: dict = {}
        self.native_errors: dict = {}
        self.queries: list = []

    def post(self, url, body, headers, timeout):
        self.queries.append(json.loads(body)["query"])
        return super().post(url, body, headers, timeout)

    def _IssueNativeObservation(self, v):
        node = copy.deepcopy(self.native.get(v["id"]))
        if node is not None:
            node.pop("updatedAt", None)   # not selected: never on the wire
        return {"issue": node}, self.native_errors.get(v["id"])


@pytest.fixture
def fake():
    return NativeFake()


def _tr(fake):
    return lt.LinearTransport(None, TEAM, "sandbox-native-obs", lambda: "token-synthetic", ORG, post=fake.post,
                              sleep=lambda s: None)


def _observed(fake):
    """The observation requests sent, and proof that nothing else (no mutation) left after the Viewer."""
    ops = [op for op in fake.http if op != "Viewer"]
    assert set(ops) <= {lt.NATIVE_OBSERVATION_OP}, ops
    assert not any(lt.is_mutation(q) for q in fake.queries)
    return len(ops)


def _incomplete(obs, reason):
    assert obs.complete is False and obs.reason == reason
    assert obs.blocked_by is None and obs.state_id is None and obs.state_name is None and obs.team_id is None
    assert obs.issue_id == ISSUE


# --- complete observations -----------------------------------------------------------------------------------------
def test_incoming_blocks_are_typed_and_directed(fake):
    fake.native[ISSUE] = _issue([_rel("rel-1", "blocks", BLOCKER), _rel("rel-2", "blocks", BLOCKER2)])
    obs = _tr(fake).observe_native(ISSUE)
    assert obs.complete and obs.reason == ""
    assert (obs.issue_id, obs.team_id, obs.state_id, obs.state_name) == (ISSUE, TEAM, "state-ready", "Ready")
    assert obs.blocked_by == (lt.NativeBlock("rel-1", BLOCKER, TEAM, ISSUE), lt.NativeBlock("rel-2", BLOCKER2, TEAM, ISSUE))
    assert _observed(fake) == 1
    sent = fake.requests[-1]
    assert sent == (lt.NATIVE_OBSERVATION_OP, {"id": ISSUE})
    q = fake.queries[-1]
    assert "inverseRelations(first: 50)" in q and "pageInfo { hasNextPage }" in q and "archivedAt" in q
    assert "updatedAt" not in q and "history" not in q


def test_no_relations_is_complete_with_empty_blockers(fake):
    fake.native[ISSUE] = _issue([])
    obs = _tr(fake).observe_native(ISSUE)
    assert obs.complete and obs.blocked_by == ()


def test_related_duplicate_similar_are_never_blocks(fake):
    fake.native[ISSUE] = _issue([_rel("rel-r", "related", PEER), _rel("rel-d", "duplicate", PEER),
                                 _rel("rel-s", "similar", PEER)])
    obs = _tr(fake).observe_native(ISSUE)
    assert obs.complete and obs.blocked_by == ()


def test_unrelated_blocks_elsewhere_do_not_appear(fake):
    # ISSUE blocks DOWNSTREAM: that edge lives in ISSUE's relations, not its inverseRelations; the inverse read holds
    # only BLOCKER -> ISSUE. An edge between two other issues never appears either.
    fake.native[ISSUE] = _issue([_rel("rel-1", "blocks", BLOCKER)])
    fake.native[DOWNSTREAM] = _issue([_rel("rel-x", "blocks", ISSUE, DOWNSTREAM)], iid=DOWNSTREAM)
    obs = _tr(fake).observe_native(ISSUE)
    assert obs.complete and [b.blocker_id for b in obs.blocked_by] == [BLOCKER]


def test_second_read_sees_a_change_with_unchanged_updated_at(fake):
    t = _tr(fake)
    fake.native[ISSUE] = _issue([_rel("rel-1", "blocks", BLOCKER)], state=("state-ready", "Ready"))
    first = t.observe_native(ISSUE)
    fake.native[ISSUE] = _issue([_rel("rel-2", "blocks", BLOCKER2)], state=("state-done", "Done"))
    assert fake.native[ISSUE]["updatedAt"] == "2026-12-20T10:00:00.000Z"   # the provider timestamp did not move
    second = t.observe_native(ISSUE)
    assert [b.blocker_id for b in first.blocked_by] == [BLOCKER] and first.state_name == "Ready"
    assert [b.blocker_id for b in second.blocked_by] == [BLOCKER2] and second.state_name == "Done"
    assert _observed(fake) == 2   # one fresh request per call


def test_prefetch_and_simulation_copies_never_answer_it(fake):
    t = _tr(fake)
    stale = _issue([])
    t._pre = {"issue": {ISSUE: stale}, "comment": {}}
    t._sim_issues[ISSUE] = stale
    fake.native[ISSUE] = _issue([_rel("rel-1", "blocks", BLOCKER)])
    obs = t.observe_native(ISSUE)
    assert [b.blocker_id for b in obs.blocked_by] == [BLOCKER] and _observed(fake) == 1


def test_observation_grants_no_write_target(fake):
    t = _tr(fake)
    fake.native[ISSUE] = _issue([_rel("rel-1", "blocks", BLOCKER)])
    t.observe_native(ISSUE)
    assert t.owned == set()


# --- incomplete observations (never empty blockers) ----------------------------------------------------------------
def test_missing_issue(fake):
    fake.native_errors[ISSUE] = "Entity not found: Issue"
    _incomplete(_tr(fake).observe_native(ISSUE), "issue_missing")


def test_null_issue_without_error(fake):
    _incomplete(_tr(fake).observe_native(ISSUE), "issue_missing")


def test_errors_with_partial_data(fake):
    fake.native[ISSUE] = _issue([_rel("rel-1", "blocks", BLOCKER)])
    fake.native[ISSUE]["inverseRelations"] = None
    fake.native_errors[ISSUE] = "Cannot return null for field inverseRelations"
    _incomplete(_tr(fake).observe_native(ISSUE), "read_errors")


def test_errors_even_with_a_whole_looking_reply(fake):
    fake.native[ISSUE] = _issue([])
    fake.native_errors[ISSUE] = "something went wrong"
    _incomplete(_tr(fake).observe_native(ISSUE), "read_errors")


def test_pagination_is_refused_not_truncated(fake):
    fake.native[ISSUE] = _issue([_rel("rel-1", "blocks", BLOCKER)], more=True)
    _incomplete(_tr(fake).observe_native(ISSUE), "relations_truncated")


def test_archived_issue(fake):
    fake.native[ISSUE] = _issue([], archived="2026-12-19T00:00:00.000Z")
    _incomplete(_tr(fake).observe_native(ISSUE), "issue_archived")


def test_reply_for_another_issue(fake):
    fake.native[ISSUE] = _issue([], iid=PEER)
    _incomplete(_tr(fake).observe_native(ISSUE), "issue_id_mismatch")


@pytest.mark.parametrize("state", [None, ("state-x", None), (None, "Ready"), ("", "Ready")])
def test_state_missing_or_partial(fake, state):
    fake.native[ISSUE] = _issue([])
    fake.native[ISSUE]["state"] = None if state is None else {"id": state[0], "name": state[1]}
    _incomplete(_tr(fake).observe_native(ISSUE), "state_missing")


@pytest.mark.parametrize("mangle", [
    lambda i: i.__setitem__("inverseRelations", None),
    lambda i: i["inverseRelations"].__setitem__("nodes", None),
    lambda i: i["inverseRelations"].__setitem__("pageInfo", None),
    lambda i: i["inverseRelations"]["pageInfo"].__setitem__("hasNextPage", None),
    lambda i: i["inverseRelations"]["nodes"].append("not-a-node"),
    lambda i: i["inverseRelations"]["nodes"].append({"id": "", "type": "blocks", "issue": _ref(BLOCKER),
                                                     "relatedIssue": _ref(ISSUE)}),
    lambda i: i["inverseRelations"]["nodes"].append({"id": "rel-t", "type": None, "issue": _ref(BLOCKER),
                                                     "relatedIssue": _ref(ISSUE)}),
    lambda i: i["inverseRelations"]["nodes"].extend([_rel(f"rel-{n}", "related", PEER) for n in range(51)]),
])
def test_malformed_relations(fake, mangle):
    fake.native[ISSUE] = _issue([])
    mangle(fake.native[ISSUE])
    _incomplete(_tr(fake).observe_native(ISSUE), "relations_malformed")


@pytest.mark.parametrize("node", [
    _rel("rel-w", "blocks", BLOCKER, PEER),       # points at another issue: not incoming to ours
    _rel("rel-w", "blocks", ISSUE, BLOCKER),      # ours blocks another: outgoing, the wrong direction
    _rel("rel-w", "blocks", ISSUE, ISSUE),        # self-edge
    _rel("rel-w", "blocks", BLOCKER, None),       # no blocked endpoint
    _rel("rel-w", "related", PEER, PEER),         # even a non-block relation must point at ours
])
def test_wrong_direction(fake, node):
    fake.native[ISSUE] = _issue([_rel("rel-1", "blocks", BLOCKER), node])
    _incomplete(_tr(fake).observe_native(ISSUE), "relation_wrong_direction")


def test_missing_blocker_endpoint(fake):
    fake.native[ISSUE] = _issue([_rel("rel-1", "blocks", None)])
    _incomplete(_tr(fake).observe_native(ISSUE), "blocker_missing")


def test_blocker_without_team(fake):
    node = _rel("rel-1", "blocks", BLOCKER)
    node["issue"]["team"] = None
    fake.native[ISSUE] = _issue([node])
    _incomplete(_tr(fake).observe_native(ISSUE), "blocker_outside_team")


def test_blocker_in_another_team(fake):
    fake.native[ISSUE] = _issue([_rel("rel-1", "blocks", BLOCKER, src_team=OTHER_TEAM)])
    _incomplete(_tr(fake).observe_native(ISSUE), "blocker_outside_team")


def test_unknown_relation_type_is_ambiguous(fake):
    fake.native[ISSUE] = _issue([_rel("rel-1", "blocked_by", BLOCKER)])
    _incomplete(_tr(fake).observe_native(ISSUE), "relation_type_unknown")


def test_repeated_relation_id_is_ambiguous(fake):
    fake.native[ISSUE] = _issue([_rel("rel-1", "blocks", BLOCKER), _rel("rel-1", "blocks", BLOCKER2)])
    _incomplete(_tr(fake).observe_native(ISSUE), "relation_ambiguous")


# --- typed refusals ------------------------------------------------------------------------------------------------
def test_issue_outside_the_team_is_refused(fake):
    fake.native[ISSUE] = _issue([_rel("rel-1", "blocks", BLOCKER)], team=OTHER_TEAM)
    with pytest.raises(lt.TransportRefused) as exc:
        _tr(fake).observe_native(ISSUE)
    assert exc.value.code == "team_pin:issue_outside_team"


def test_issue_without_team_is_refused(fake):
    fake.native[ISSUE] = _issue([], team=None)
    with pytest.raises(lt.TransportRefused) as exc:
        _tr(fake).observe_native(ISSUE)
    assert exc.value.code == "team_pin:issue_outside_team"


@pytest.mark.parametrize("bad", ["", "KAN-12", None, 12, "not-a-uuid"])
def test_non_immutable_id_is_refused_before_any_request(fake, bad):
    t = _tr(fake)
    with pytest.raises(lt.TransportRefused) as exc:
        t.observe_native(bad)
    assert exc.value.code == "native_observation:issue_id_invalid"
    assert _observed(fake) == 0


def test_no_reply_is_a_linear_error_not_an_observation(fake):
    t = _tr(fake)
    fake.lose.add(lt.NATIVE_OBSERVATION_OP)
    with pytest.raises(lt.LinearError):
        t.observe_native(ISSUE)


# --- zero mutations, and nothing new on the normal paths ------------------------------------------------------------
def test_dry_run_transport_reads_it_and_records_no_mutation(fake):
    t = lt.DryRunTransport(None, TEAM, "sandbox-native-obs", lambda: "token-synthetic", ORG, post=fake.post,
                           sleep=lambda s: None)
    fake.native[ISSUE] = _issue([_rel("rel-1", "blocks", BLOCKER)])
    assert t.observe_native(ISSUE).complete and t.recorded == []
    assert _observed(fake) == 1


@pytest.mark.parametrize("case", ["archive", "destination", "related_missing", "related_foreign", "repeat", "invalid"])
def test_incomplete_native_graph(fake, case):
    issue = _issue([_rel("rel-a", "blocks", BLOCKER)])
    nodes = issue["inverseRelations"]["nodes"]
    if case == "archive":
        del issue["archivedAt"]
    elif case == "destination":
        nodes[0]["relatedIssue"] = _ref(ISSUE, OTHER_TEAM)
    elif case == "related_missing":
        nodes.append(_rel("rel-b", "related", None))
    elif case == "related_foreign":
        nodes.append(_rel("rel-b", "related", PEER, src_team=OTHER_TEAM))
    elif case == "repeat":
        nodes.append(_rel("rel-b", "blocks", BLOCKER))
    else:
        nodes.append(_rel("rel-b", "blocks", "not-a-uuid"))
    fake.native[ISSUE] = issue
    obs = _tr(fake).observe_native(ISSUE)
    if case == "related_foreign":
        assert obs.complete and len(obs.blocked_by) == 1 and obs.blocked_by[0].blocker_id == BLOCKER
    else:
        assert not obs.complete and obs.blocked_by is None


@pytest.mark.parametrize("case,cards", [("raised", 1), ("raised", 4), ("incomplete", 1)])
def test_a_claim_refusal_names_the_exception_behind_it(tmp_path, monkeypatch, all_assignees_spawnable, fake,
                                                       case, cards):
    """t_2ce8f50b: the gateway held the pre-#1179 settings module, so ``bind`` raised, and the refusal said only
    ``linear_native_unknown``. One card is an earlier tick, four the 17:48:51 one (quota 4, allowance 16)."""
    import json
    import types
    from hermes_cli import kanban_db as kb, kanban_backend_setting as settings
    from hermes_cli.kanban_mirror_egress import synthetic_text
    from tests.hermes_cli.test_kanban_linear_b2 import _id, _linear_home
    from tests.hermes_cli.test_kanban_linear_transport import _rid
    from tests.hermes_cli.test_kanban_linear_w5 import cli

    _linear_home(tmp_path, monkeypatch, fake)
    tids = [_id(cli("create", synthetic_text(i, 3), "--assignee", "lane-a", "--json")) for i in range(cards)]
    with kb.connect_closing() as conn:
        for tid in tids:
            iid = _rid(conn, "card", tid)
            fake.native[iid] = _issue(iid=iid, more=case == "incomplete")
    detail = None
    if case == "raised":
        old = types.ModuleType(settings.__name__)
        vars(old).update({k: v for k, v in vars(settings).items() if k != "MORATORIUM_INTAKE_KEY"})
        monkeypatch.setattr(lt, "settings", old)
        detail = (f"AttributeError: module '{settings.__name__}' has no attribute 'MORATORIUM_INTAKE_KEY'")
    with kb.connect_closing() as conn:
        result = kb.dispatch_once(conn, board="default", spawn_limit=cards, reconcile_orphans=False,
                                  spawn_fn=lambda task, ws, board=None: None)
        line = "linear_native_unknown" + (f" ({detail})" if detail else "")
        assert result.spawned == [] and result.claim_refusals == dict.fromkeys(tids, line)
        for tid in tids:
            assert kb.get_task(conn, tid).status == "ready"
            payload = json.loads(conn.execute("SELECT payload FROM task_events WHERE task_id=? "
                                              "AND kind='claim_rejected' ORDER BY id DESC", (tid,)).fetchone()[0])
            assert (payload["reason"], payload.get("detail")) == ("linear_native_unknown", detail)


@pytest.mark.parametrize("message,shown", [
    ("two\nlines " + "x" * 500, ("two lines " + "x" * 500)[:160]),
    ("refused for ghp_" + "a1B2" * 9, None),
    ("GET https://user:hunter2pass@linear.example/graphql failed", None),
    ("credential lookup failed\npassword: sample-private-value", None),
])
def test_a_claim_refusal_detail_is_one_bounded_redacted_line(monkeypatch, message, shown):
    from types import SimpleNamespace
    from hermes_cli import kanban_linear_out as lo

    def bind(conn):
        raise ValueError(message)

    monkeypatch.setattr(lo, "_claim_snapshot", lambda conn, tid: ("e", tid, "r", 1))
    with pytest.raises(lo.LinearOutRefused) as err:
        lo._observe_claim(None, "t_1", SimpleNamespace(enrollment_id="e", transport=SimpleNamespace(bind=bind)))
    assert err.value.code == str(err.value) == "linear_native_unknown"
    assert err.value.detail.startswith("ValueError: ")
    if shown:
        assert err.value.detail == "ValueError: " + shown
    else:
        assert "a1B2" * 9 not in err.value.detail and "hunter2pass" not in err.value.detail
        assert "sample-private-value" not in err.value.detail
        assert err.value.detail != "ValueError: " + " ".join(message.split())


@pytest.mark.parametrize("case", ["block", "unknown", "done", "offline", "stale", "clear"])
def test_claim_observes_native_before_execution(tmp_path, monkeypatch, all_assignees_spawnable, fake, case):
    import contextlib
    from hermes_cli import kanban_db as kb
    from tests.hermes_cli.test_kanban_linear_b2 import _id, _linear_home
    from tests.hermes_cli.test_kanban_linear_transport import _rid
    from tests.hermes_cli.test_kanban_linear_w5 import cli

    _linear_home(tmp_path, monkeypatch, fake)
    tid = _id(cli("create", "alpha card", "--assignee", "lane-a", "--json"))
    with contextlib.closing(kb.connect()) as conn:
        iid = _rid(conn, "card", tid)
    nodes = [_rel("rel-a", "blocks", BLOCKER, iid)] if case == "block" else []
    fake.native[iid] = _issue(nodes, iid=iid, more=case == "unknown")
    if case == "done":
        fake.native[iid]["state"] = {"id": "state-done", "name": "Done"}
    if case == "offline":
        fake.lose.add(lt.NATIVE_OBSERVATION_OP)
    if case == "stale":
        original = lt.LinearTransport.observe_native

        def changed(self, issue_id):
            result = original(self, issue_id)
            with contextlib.closing(kb.connect()) as other:
                other.execute("UPDATE kanban_linear_out_confirmed SET generation=generation+1 WHERE key=?", (tid,))
                other.commit()
            return result

        monkeypatch.setattr(lt.LinearTransport, "observe_native", changed)
    step = cli("claim", tid)
    if case == "stale":
        assert "linear_observation_stale" in step["stderr"], step
    assert step["exit"] == (0 if case == "clear" else 1), step
    assert lt.NATIVE_OBSERVATION_OP in fake.ops()
    with contextlib.closing(kb.connect()) as conn:
        assert kb.get_task(conn, tid).status == ("running" if case == "clear" else "ready")
        assert conn.execute("SELECT count(*) FROM task_runs").fetchone()[0] == int(case == "clear")


@pytest.mark.parametrize("local_done,remote_done", [(True, True), (False, True), (True, False)])
def test_native_edge_requires_both_completion_signals(tmp_path, monkeypatch, all_assignees_spawnable,
                                                     fake, local_done, remote_done):
    from hermes_cli import kanban_db as kb
    from tests.hermes_cli.test_kanban_linear_b2 import _id, _linear_home
    from tests.hermes_cli.test_kanban_linear_transport import _rid
    from tests.hermes_cli.test_kanban_linear_w5 import cli

    _linear_home(tmp_path, monkeypatch, fake)
    parent, child = [_id(cli("create", t, "--assignee", "lane-a", "--json")) for t in ("alpha card", "bravo card")]
    with kb.connect_closing() as conn:
        pid, cid = [_rid(conn, "card", t) for t in (parent, child)]
    if local_done:
        fake.native[pid] = _issue(iid=pid)
        assert cli("claim", parent)["exit"] == 0
        assert cli("complete", parent, "--summary", "alpha bravo")["exit"] == 0
    edge = _rel("rel-a", "blocks", pid, cid)
    edge["issue"]["state"] = {"type": "completed" if remote_done else "started"}
    fake.native[cid] = _issue([edge], iid=cid)
    assert (cli("claim", child)["exit"] == 0) == (local_done and remote_done)


def test_uppercase_input_uses_canonical_linear_uuid(fake):
    fake.native[ISSUE] = _issue()
    assert _tr(fake).observe_native(ISSUE.upper()).complete


def test_operation_is_a_query_outside_docs():
    assert not lt.is_mutation(lt._NATIVE_OBSERVATION)
    assert lt.NATIVE_OBSERVATION_OP not in lt.DOCS
    assert all("inverseRelations" not in d for d in (*lt.DOCS.values(), lt.READ_BATCH, lt.ISSUES_WITH_TEAM))
