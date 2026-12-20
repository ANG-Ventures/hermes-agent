"""Human workflow edits are requests, never execution authority."""
from __future__ import annotations

import contextlib
import json
import sys

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_linear_in as li
from hermes_cli import kanban_linear_out as lo
from hermes_cli import kanban_linear_transport as lt
from tests.hermes_cli.test_kanban_linear_b2 import _id, _linear_home
from tests.hermes_cli.test_kanban_linear_transport import PERSON, FakeLinear, _rid
from tests.hermes_cli.test_kanban_linear_w5 import cli

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="fcntl board sync lock")



# --- harness ---------------------------------------------------------------------------------------------------------

def _sync() -> dict:
    lt._MEMO.clear()            # a sync tick is a new process: Viewer/Team are memoized per process
    return cli("linear-sync")


def _spy(monkeypatch) -> list:
    """Record (issue id, Linear state name, state type, actor in the node's newest history row, what _remote
    returned). Observation only: the real method's result is returned unchanged."""
    seen, real = [], lt.LinearTransport._remote

    def spy(self, n):
        got = real(self, n)
        hist = (n.get("history") or {}).get("nodes") or []
        last = max(hist, key=lambda h: h.get("createdAt") or "", default={})
        seen.append({"issue": n.get("id"), "state": (n.get("state") or {}).get("name"),
                     "state_type": (n.get("state") or {}).get("type"),
                     "history_actor": (last.get("actor") or {}).get("id"),
                     "returned": None if got is None else {
                         k: getattr(got, k) for k in ("task_id", "actor", "title", "description", "priority",
                                                      "state_type")}})
        return got
    monkeypatch.setattr(lt.LinearTransport, "_remote", spy)
    return seen


def _durable(conn, tid: str) -> dict:
    """Everything a worker or operator could see about the card on the board, as raw rows."""
    return {
        "conflict": [r[0] for r in conn.execute(
            "SELECT reason FROM kanban_linear_out_conflict WHERE key = ?", (tid,))],
        "events": [(r[0], r[1]) for r in conn.execute(
            "SELECT kind, COALESCE(payload, '') FROM task_events WHERE task_id = ? ORDER BY id", (tid,))],
        "comments": [(r[0], r[1]) for r in conn.execute(
            "SELECT author, body FROM task_comments WHERE task_id = ? ORDER BY id", (tid,))],
    }


def _snap(fake, tid: str, since: int) -> dict:
    with contextlib.closing(kb.connect()) as conn:
        iid = _rid(conn, "card", tid)
        task = kb.get_task(conn, tid)
        return {
            "local": task.status, "remote": fake.issues[iid]["state"], "out_state": lo.card_state(conn, tid),
            "runs": conn.execute("SELECT COUNT(*) FROM task_runs WHERE task_id = ?", (tid,)).fetchone()[0],
            "update_keys": [sorted(v["input"]) for op, v in fake.requests[since:]
                            if op == "IssueUpdate" and v["id"] == iid],
            "update_state": [v["input"].get("stateId") for op, v in fake.requests[since:]
                             if op == "IssueUpdate" and v["id"] == iid],
            **_durable(conn, tid),
        }


def _bound_card(tmp_path, monkeypatch, fake, *, send=None, title="alpha card") -> tuple:
    """Baseline: a card mirrored and CONFIRMED on its bound issue."""
    _linear_home(tmp_path, monkeypatch, fake, send=send)
    tid = _id(cli("create", title, "--assignee", "lane-a", "--json"))
    assert _sync()["exit"] == 0
    with contextlib.closing(kb.connect()) as conn:
        iid = _rid(conn, "card", tid)
        assert (kb.get_task(conn, tid).status, lo.card_state(conn, tid)) == ("ready", lo.CONFIRMED)
    assert fake.issues[iid]["state"] == "state-ready"
    return tid, iid


def _mentions_both(rows: dict, base: dict, local: str, linear: str) -> list:
    """New durable rows (conflict / event / comment) naming BOTH the local status and the person's Linear state."""
    new = [*[r for r in rows["conflict"] if r not in base["conflict"]],
           *[json.dumps(r) for r in rows["events"][len(base["events"]):]],
           *[json.dumps(r) for r in rows["comments"][len(base["comments"]):]]]
    return [r for r in new if local.lower() in r.lower() and linear.lower() in r.lower()]


# --- positive control: the same fake and CLI path DO carry a person's text -------------------------------------------

def test_control_person_title_through_the_same_fake_is_imported(tmp_path, monkeypatch, all_assignees_spawnable):
    fake = FakeLinear()
    tid, iid = _bound_card(tmp_path, monkeypatch, fake)
    seen = _spy(monkeypatch)
    fake.person_edit(iid, title="bravo card")
    step = _sync()
    assert step["exit"] == 0 and "applied=1" in step["stdout"], step
    with contextlib.closing(kb.connect()) as conn:
        assert kb.get_task(conn, tid).title == "bravo card"
        conn.row_factory = None
        edited = [r for r in conn.execute("SELECT * FROM task_events WHERE task_id = ? AND kind = 'edited'", (tid,))]
    assert len(edited) == 1 and f"linear:{PERSON}" in json.dumps(edited[0], default=str), edited
    hit = [s for s in seen if s["issue"] == iid]
    assert hit and hit[-1]["returned"]["title"] == "bravo card" and hit[-1]["returned"]["actor"] == PERSON


# --- 4. a person moves a PARENT to Done while its child is gated on it -------------------------------------------------

def test_invariant_person_done_on_a_parent_releases_no_child_and_starts_no_run(tmp_path, monkeypatch,
                                                                              all_assignees_spawnable):
    fake = FakeLinear()
    _linear_home(tmp_path, monkeypatch, fake)
    parent = _id(cli("create", "alpha card", "--assignee", "lane-a", "--json"))
    child = _id(cli("create", "bravo card", "--assignee", "lane-a", "--json"))
    assert cli("link", parent, child)["exit"] == 0
    assert _sync()["exit"] == 0
    with contextlib.closing(kb.connect()) as conn:
        piid = _rid(conn, "card", parent)
        assert (kb.get_task(conn, parent).status, kb.get_task(conn, child).status) == ("ready", "todo")
        events_before = _durable(conn, child)["events"]
    fake.person_edit(piid, state="state-done")
    for _ in (1, 2):
        n = len(fake.requests)
        assert _sync()["exit"] == 3
        p, c = _snap(fake, parent, n), _snap(fake, child, n)
        assert (p["local"], p["remote"], p["runs"]) == ("ready", "state-done", 0)
        assert (c["local"], c["remote"], c["runs"]) == ("todo", "state-todo", 0)
        assert c["events"] == events_before                       # no promotion / unblock / claim on the child
    with contextlib.closing(kb.connect()) as conn:
        assert conn.execute("SELECT COUNT(*) FROM task_runs").fetchone()[0] == 0


@pytest.mark.parametrize("state", ["state-done", "state-running", "state-archived", "state-blocked"])
def test_invariant_no_status_verb_or_run_on_any_person_status(tmp_path, monkeypatch, all_assignees_spawnable, state):
    fake = FakeLinear()
    tid, iid = _bound_card(tmp_path, monkeypatch, fake)
    called = []
    for verb in ("complete_task", "archive_task", "block_task", "unblock_task", "claim_task", "recompute_ready"):
        if hasattr(kb, verb):
            real = getattr(kb, verb)
            monkeypatch.setattr(kb, verb, lambda *a, _v=verb, _r=real, **k: (called.append(_v), _r(*a, **k))[1])
    fake.person_edit(iid, state=state)
    assert _sync()["exit"] == 3 and _sync()["exit"] == 3
    got = _snap(fake, tid, 0)
    assert [v for v in called if v != "recompute_ready"] == [] and got["runs"] == 0 and got["local"] == "ready"



@pytest.mark.parametrize("local", [False, True])
def test_reconcile_status_hold_without_another_person_edit(tmp_path, monkeypatch, all_assignees_spawnable, local):
    fake = FakeLinear()
    tid, iid = _bound_card(tmp_path, monkeypatch, fake, send="deferred")
    fake.person_edit(iid, state="state-blocked")
    assert _sync()["exit"] == 3
    if local:
        with kb.connect_closing() as conn:
            assert kb.block_task(conn, tid, reason="alpha bravo", kind="needs_input")
        monkeypatch.setattr(lt.LinearTransport, "list_issues", lambda self, cursor: li.Page((), cursor))
    else:
        fake.issues[iid]["state"] = "state-ready"
        fake._touch(iid)  # integration account
    assert _sync()["exit"] == 0
    assert _snap(fake, tid, 0)["out_state"] == lo.CONFIRMED


@pytest.mark.parametrize("origin", [False, True])
def test_workflow_reversion_independent_of_description_and_relations(tmp_path, monkeypatch,
                                                                     all_assignees_spawnable, origin):
    fake = FakeLinear()
    tid, iid = _bound_card(tmp_path, monkeypatch, fake)
    fake.person_edit(iid, state="state-done")
    assert _sync()["exit"] == 3
    if origin:
        fake.person_edit(iid, state="state-ready", description="origin: vendor notes\n\nPlan A")
    else:
        original = fake._IssueNativeObservation

        def truncated(v):
            result, error = original(v)
            result["issue"]["inverseRelations"]["pageInfo"]["hasNextPage"] = True
            return result, error

        monkeypatch.setattr(fake, "_IssueNativeObservation", truncated)
        fake.person_edit(iid, state="state-ready")
    assert _sync()["exit"] == (3 if origin else 0)
    with kb.connect_closing() as conn:
        assert _durable(conn, tid)["conflict"] == ([lo.ORIGIN_LINE] if origin else [])
    assert cli("claim", tid)["exit"] != 0
    assert _snap(fake, tid, 0)["runs"] == 0


def test_person_reverts_request_without_local_execution(tmp_path, monkeypatch, all_assignees_spawnable):
    fake = FakeLinear()
    tid, iid = _bound_card(tmp_path, monkeypatch, fake)
    fake.person_edit(iid, state="state-done")
    assert _sync()["exit"] == 3
    fake.person_edit(iid, state="state-ready")
    assert _sync()["exit"] == 0
    snap = _snap(fake, tid, 0)
    assert snap["runs"] == 0 and snap["out_state"] == lo.CONFIRMED


def test_required_person_done_leaves_a_durable_request_naming_both_states_once(tmp_path, monkeypatch,
                                                                              all_assignees_spawnable):
    fake = FakeLinear()
    tid, iid = _bound_card(tmp_path, monkeypatch, fake)
    with contextlib.closing(kb.connect()) as conn:
        base = _durable(conn, tid)
    fake.person_edit(iid, state="state-done")
    step = _sync()
    with contextlib.closing(kb.connect()) as conn:
        first = _mentions_both(_durable(conn, tid), base, "ready", "done")
    assert first, "no durable request or conflict row names both local=ready and linear=Done"
    assert tid in step["stdout"], f"receipt is silent: {step['stdout']!r}"
    _sync()                                                       # replay: no duplicate
    with contextlib.closing(kb.connect()) as conn:
        assert _mentions_both(_durable(conn, tid), base, "ready", "done") == first


@pytest.mark.parametrize("send", [None, "deferred"])
def test_required_no_status_overwrite_of_a_persons_move_before_a_request(tmp_path, monkeypatch,
                                                                        all_assignees_spawnable, send):
    fake = FakeLinear()
    tid, iid = _bound_card(tmp_path, monkeypatch, fake, send=send)
    fake.person_edit(iid, state="state-done")
    _sync()
    n = len(fake.requests)
    cli("edit", tid, "--title", "alpha card two")
    _sync()
    got = _snap(fake, tid, n)
    assert got["remote"] == "state-done" and all(s in (None, "state-done") for s in got["update_state"]), got


def test_required_concurrent_local_block_and_person_done_is_an_explicit_conflict(tmp_path, monkeypatch,
                                                                                all_assignees_spawnable):
    fake = FakeLinear()
    tid, iid = _bound_card(tmp_path, monkeypatch, fake, send="deferred")
    cli("block", tid, "alpha bravo", "--kind", "transient")
    with contextlib.closing(kb.connect()) as conn:
        base = _durable(conn, tid)
    fake.person_edit(iid, state="state-done")
    n = len(fake.requests)
    _sync()
    got = _snap(fake, tid, n)
    assert got["remote"] == "state-done" and got["local"] == "blocked", got   # both states preserved
    with contextlib.closing(kb.connect()) as conn:
        first = _mentions_both(_durable(conn, tid), base, "blocked", "done")
    assert first, "no explicit conflict names both local=blocked and linear=Done"
    _sync()
    with contextlib.closing(kb.connect()) as conn:
        assert _mentions_both(_durable(conn, tid), base, "blocked", "done") == first

@pytest.mark.parametrize("send", [None, "deferred"])
def test_edit_before_poll_preserves_status(tmp_path, monkeypatch, all_assignees_spawnable, send):
    fake = FakeLinear()
    tid, iid = _bound_card(tmp_path, monkeypatch, fake, send=send)
    fake.person_edit(iid, state="state-done")
    cli("edit", tid, "--title", "alpha card two")
    assert cli("claim", tid)["exit"] != 0
    assert fake.issues[iid]["state"] == "state-done"
    assert _snap(fake, tid, 0)["runs"] == 0
