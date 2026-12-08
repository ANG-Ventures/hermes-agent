"""t_671c1ea1: the boomerang wake's executor-guarded "yes" verbs.

``complete`` on mechanical_wake / review_park_return / blocked_assess and ``approve`` on own_repo_review_human. The
executor (never the child) re-checks GitHub (the ``pr_read_fn`` / ``is_live_fn`` / ``stamp_fn`` seams of
gateway/kanban_boomerang_yes.py) and the board; any failed check is a ``surface`` naming it, with zero writes. A moved
card is still refused as before. Real temp board + real claims through ``dispatch`` (the dispatch suite's fixture).
"""
from __future__ import annotations

import json
import time

import pytest

from gateway import kanban_boomerang_wake as ah
from gateway import kanban_boomerang_yes as yes
from hermes_cli import kanban_db as kb

from tests.gateway.test_kanban_boomerang_wake_dispatch import (  # noqa: F401  (env is a fixture)
    REPO, _block, _card, _claimed_entry, _green, _human_handback, _park_return, _resolved_retry, _run, _sub,
    _tick, _verdict, env,
)

HEAD = "c" * 40
MERGE = "e" * 40


@pytest.fixture
def gh(env):
    """PR state per (repo, n) for the yes-verb guard, the live-tree answer, and the recorded stamps."""
    prs: dict = {}
    live: dict = {"answer": True}
    stamps: list = []
    stamp_answer: dict = {"posted": True, "detail": "RELEASE=merged"}
    mp = env["monkeypatch"]

    def fake_read(repo, n):
        pr = prs.get((repo.lower(), int(n)))
        if isinstance(pr, dict) and pr.get("head_ref") is None:   # default: the branch names every card on the board
            with kb.connect_closing() as conn:
                ids = [r[0] for r in conn.execute("SELECT id FROM tasks")]
            pr = {**pr, "head_ref": "daedalus/" + "".join(f"{t}/x/" for t in ids)}
        return pr

    mp.setattr(yes, "pr_read_fn", fake_read)
    mp.setattr(yes, "is_live_fn", lambda repo, sha: live["answer"])

    def fake_stamp(card, head, pr, items, batch_id):
        stamps.append((card, head, pr, items, batch_id))
        return stamp_answer["posted"], stamp_answer["detail"]

    mp.setattr(yes, "stamp_fn", fake_stamp)
    gate: dict = {"why": None}
    mp.setattr(yes, "close_gate_fn", lambda conn, tid: gate["why"], raising=False)
    return {"prs": prs, "live": live, "stamps": stamps, "stamp": stamp_answer, "gate": gate}


def _pr(gh, n, state="merged", head=HEAD, draft=False, repo=REPO, head_ref=None):
    gh["prs"][(repo.lower(), n)] = {"state": state, "draft": draft, "head": head, "head_ref": head_ref,
                                    "merge_sha": MERGE if state == "merged" else ""}


def _set(tid, **cols):
    with kb.connect_closing() as conn, kb.write_txn(conn):
        for k, v in cols.items():
            conn.execute(f"UPDATE tasks SET {k} = ? WHERE id = ?", (v, tid))


def _receipts(tid) -> list:
    with kb.connect_closing() as conn:
        return [e.payload for e in kb.list_events(conn, tid) if e.kind == ah.RECEIPT_KIND]


def _status(tid) -> str:
    with kb.connect_closing() as conn:
        return kb.get_task(conn, tid).status


def _mechanical(env, *, status="blocked", result=f"PR {REPO}#71 merged", body=None) -> dict:
    tid = _card(env, body=body) if body is not None else _card(env)
    _set(tid, status=status, result=result)
    with kb.connect_closing() as conn, kb.write_txn(conn):
        conn.execute("INSERT INTO task_events (task_id, kind, payload, created_at) VALUES (?,?,?,?)",
                     (tid, "mechanical_wake", json.dumps({"by": "card-mechanical-wake", "source": "detached-run",
                                                          "episode": "detached:r1", "text": "job x rc=0"}),
                      int(time.time())))
    _tick(env)
    keys = [e["key"] for e in env["dispatched"] if e["row"] == "mechanical_wake" and e["task_id"] == tid]
    assert len(keys) == 1, env["dispatched"]
    return ah.BoomerangWakeState().get_claim(keys[0])


# --- complete: guard passes -----------------------------------------------------------------------------------

def test_mechanical_wake_complete_closes_a_blocked_card_with_merged_pr(env, gh):
    _pr(gh, 71)
    entry = _mechanical(env)
    res = ah.execute_verdict(entry, _verdict(entry, "complete", summary="blocker PR merged and live"))
    assert res["ok"] and res["action"] == "complete", res
    tid = entry["task_id"]
    assert _status(tid) == "done"
    rec = _receipts(tid)
    assert len(rec) == 1 and rec[0]["action"] == "complete" and rec[0]["operator_kind"] == "machine"
    with kb.connect_closing() as conn:
        bodies = [c.body for c in kb.list_comments(conn, tid)]
    assert any("guarded complete" in b and entry["delegation_id"] in b for b in bodies), bodies


def test_guarded_complete_keeps_the_cards_stored_result(env, gh):
    """Prism fcb1c6c24780: complete_task stores ``result`` from its argument; the guarded close must not erase it."""
    _pr(gh, 71)
    result = f"PR {REPO}#71 merged; artifact at /tmp/report"
    entry = _mechanical(env, result=result)
    res = ah.execute_verdict(entry, _verdict(entry, "complete", summary="verified"))
    assert res["ok"], res
    with kb.connect_closing() as conn:
        task = kb.get_task(conn, entry["task_id"])
    assert (task.status, task.result) == ("done", result)


def test_default_close_gate_reads_the_closers_latest(monkeypatch):
    """The real seam: close_on.latest through the merge pass's gate-setter; only `merged` (or no gate) passes, an
    unloadable reader refuses."""
    from types import SimpleNamespace

    from hermes_cli import kanban_close_on_guard as g

    state = {"st": None}
    lib = SimpleNamespace(latest=lambda con, tid, trusted, is_machine: state["st"],
                          parse_release=lambda raw: {"kind": "merged"} if raw == "merged" else {"kind": "gate"})
    mods = {"close_on": lib, "our_authors": SimpleNamespace(is_ours=lambda a: True, is_machine=lambda b: False),
            "operator_identity": SimpleNamespace(is_operator=lambda a: True)}
    monkeypatch.setattr(g, "_load", lambda name: mods.get(name))
    assert yes._default_close_gate(None, "t_x") is None
    state["st"] = {"raw": "merged"}
    assert yes._default_close_gate(None, "t_x") is None
    state["st"] = {"raw": "manual: Ace reads the dashboard"}
    assert "manual: Ace reads the dashboard" in yes._default_close_gate(None, "t_x")
    mods.pop("close_on")
    assert "unavailable" in yes._default_close_gate(None, "t_x")


def test_live_proof_owed_closes_with_proof_line_and_live_merge(env, gh):
    _pr(gh, 71)
    entry = _mechanical(env, body="Ship it.\nlive-evidence: yes: the gateway logs X after restart")
    res = ah.execute_verdict(entry, _verdict(entry, "complete", proof="gateway.log 19:02 shows X at pid 4242"))
    assert res["ok"], res
    assert _status(entry["task_id"]) == "done"


def test_park_return_complete_closes_a_review_card_with_merged_pr(env, gh):
    _pr(gh, 3401)
    tid = _card(env)
    _sub(tid)
    _park_return(tid, result=f"PR {REPO}#3401 merged")
    env["health"][(REPO, 3401)] = {"state": "merged", "merged": True, "failing": [], "head": HEAD}
    _tick(env)
    entry = ah.BoomerangWakeState().get_claim(env["dispatched"][-1]["key"])
    assert entry["row"] == "review_park_return"
    res = ah.execute_verdict(entry, _verdict(entry, "complete", summary="merged, nothing owed"))
    assert res["ok"], res
    assert _status(tid) == "done" and len(_receipts(tid)) == 1


def test_blocked_assess_complete_closes_the_blocked_card(env, gh):
    _pr(gh, 72)
    tid = _card(env)
    _sub(tid)
    _set(tid, result=f"PR {REPO}#72 merged")
    _block(tid)
    _tick(env)
    entry = ah.BoomerangWakeState().get_claim(env["dispatched"][-1]["key"])
    assert entry["row"] == "blocked_assess"
    res = ah.execute_verdict(entry, _verdict(entry, "complete", summary="deliverable merged"))
    assert res["ok"], res
    assert _status(tid) == "done"


def test_blocked_assess_retry_unblocks_today(env, gh):
    """Item 2: a proven retry on a blocked card already unblocks it (kb.unblock_task); not surface."""
    tid = _card(env)
    _sub(tid)
    _block(tid)
    _tick(env)
    entry = env["dispatched"][-1]
    _run(env, entry, "completed", _resolved_retry(entry))
    assert ah.BoomerangWakeState().get_claim(entry["key"])["outcome"] == "retry"
    assert _status(tid) not in ("blocked", "done"), _status(tid)


# --- complete: each guard failure surfaces with zero writes -----------------------------------------------------

def _assert_surfaced(res, entry, needle, status):
    assert not res["ok"] and res.get("surface") and res["action"] == "surface", res
    assert needle in res["reason"], res
    assert needle in res["summary"], res
    assert _status(entry["task_id"]) == status and _receipts(entry["task_id"]) == []


@pytest.mark.parametrize("arm,needle", [
    ("pr_open", "is open, not merged"),
    ("pr_unreadable", "unreadable"),
    ("no_pr", "names no PR of its own"),
    ("body_pr_open", "is open, not merged"),
    ("proof_missing", "carries no proof line"),
    ("proof_missing_bullet", "carries no proof line"),   # Prism 47d6bb89bd2b: `- LIVE:` is a LIVE line
    ("foreign_pr_open", "is open, not merged"),         # Prism 1a234ec78985: a non-fleet PR the body names
    ("close_gate", "close-on gate holds it"),           # Prism d6a1ffe3e929: a manual close-on gate on the card
    ("not_live", "not in the live tree"),
    ("live_unknown", "unknown live tree"),
    ("switch", "guarded complete disabled"),
])
def test_complete_guard_failure_surfaces(env, gh, arm, needle):
    _pr(gh, 71)
    body = None
    result = f"PR {REPO}#71 merged"
    if arm == "pr_open":
        _pr(gh, 71, state="open")
    elif arm == "pr_unreadable":   # #71 proves ownership; the body's #90 cannot be read
        body = f"Depends on {REPO}#90 landing."
    elif arm == "no_pr":
        result = "done, nothing to ship"
    elif arm == "body_pr_open":
        body = f"Depends on {REPO}#90 landing."
        _pr(gh, 90, state="open")
    elif arm == "proof_missing_bullet":
        body = "Done when:\n- LIVE: verify the new endpoint in production after deploy"
    elif arm == "foreign_pr_open":
        body = "Needs https://github.com/someone-else/lib/pull/5 merged first."
        _pr(gh, 5, state="open", repo="someone-else/lib")
    elif arm == "close_gate":
        gh["gate"]["why"] = "the card's close-on gate holds it: manual: Ace reads the dashboard"
    elif arm in ("proof_missing", "not_live", "live_unknown"):
        body = "LIVE: the gateway restart picks it up"
        gh["live"]["answer"] = {"not_live": False, "live_unknown": None}.get(arm, True)
    elif arm == "switch":
        from hermes_constants import get_hermes_home

        stop = get_hermes_home() / "state" / yes.COMPLETE_STOP_FILE
        stop.parent.mkdir(parents=True, exist_ok=True)
        stop.write_text("", encoding="utf-8")
    entry = _mechanical(env, result=result, body=body)
    kw = {} if arm.startswith("proof_missing") else {"proof": "observed X"}
    res = ah.execute_verdict(entry, _verdict(entry, "complete", **kw))
    _assert_surfaced(res, entry, needle, "blocked")


def test_complete_refuses_a_running_card(env, gh):
    _pr(gh, 71)
    entry = _mechanical(env, status="running")
    res = ah.execute_verdict(entry, _verdict(entry, "complete"))
    _assert_surfaced(res, entry, "card is running", "running")


def test_complete_refuses_an_open_blocking_parent(env, gh):
    _pr(gh, 71)
    with kb.connect_closing() as conn:
        parent = kb.create_task(conn, title="parent", assignee="worker")
    entry = _mechanical(env)
    with kb.connect_closing() as conn, kb.write_txn(conn):
        conn.execute("INSERT INTO task_links (parent_id, child_id, kind) VALUES (?,?,?)",
                     (parent, entry["task_id"], "blocks"))
    res = ah.execute_verdict(entry, _verdict(entry, "complete"))
    _assert_surfaced(res, entry, f"blocking parent not done: {parent}", "blocked")


def test_complete_on_a_moved_card_is_refused_as_before(env, gh):
    """The superseded/moved-card guard runs first and is unchanged."""
    _pr(gh, 71)
    entry = _mechanical(env)
    with kb.connect_closing() as conn:
        kb.add_comment(conn, entry["task_id"], "apollo", "owner acted")
    res = ah.execute_verdict(entry, _verdict(entry, "complete"))
    assert not res["ok"] and res["reason"] == "state moved" and not res.get("surface"), res
    assert _status(entry["task_id"]) == "blocked" and _receipts(entry["task_id"]) == []


def test_complete_stays_refused_on_rows_outside_the_table(env, gh):
    _pr(gh, 71)
    tid = _card(env)
    _sub(tid)
    _human_handback(tid, 3201)
    _green(env, 3201)
    _tick(env)
    entry = ah.BoomerangWakeState().get_claim(env["dispatched"][-1]["key"])
    res = ah.execute_verdict(entry, _verdict(entry, "complete"))
    assert not res["ok"] and res.get("refused"), res


# --- approve ----------------------------------------------------------------------------------------------------

def _human_entry(env, gh, pr=3201, head=HEAD):
    _green(env, pr, head)
    _pr(gh, pr, state="open", head=head)
    tid = _card(env)
    _sub(tid)
    _human_handback(tid, pr)
    _tick(env)
    entry = ah.BoomerangWakeState().get_claim(env["dispatched"][-1]["key"])
    assert entry["row"] == "own_repo_review_human" and entry["pr"] == f"{REPO}#{pr}", entry
    return entry


def test_approve_posts_one_stamp_and_a_receipt_card_stays_in_review(env, gh):
    entry = _human_entry(env, gh)
    res = ah.execute_verdict(entry, _verdict(entry, "approve", head=HEAD, summary="read passes"))
    assert res["ok"] and res["action"] == "approve", res
    assert gh["stamps"] == [(entry["task_id"], HEAD, f"{REPO}#3201", ["pytest -q: 3 passed"], entry["delegation_id"])]
    rec = _receipts(entry["task_id"])
    assert len(rec) == 1 and rec[0]["action"] == "approve"
    assert _status(entry["task_id"]) == "review"


@pytest.mark.parametrize("arm,needle", [
    ("head_moved", "head moved"),
    ("closed", "is closed"),
    ("merged", "is merged"),
    ("draft", "is a draft"),
    ("short_head", "no 40-hex head"),
    ("unreadable", "unreadable"),
    ("refused", "stamp refused: REFUSED -- Prism P1 open"),
    ("switch", "approve disabled"),
])
def test_approve_failure_surfaces_naming_why(env, gh, arm, needle):
    entry = _human_entry(env, gh)
    head = HEAD
    if arm == "head_moved":
        _pr(gh, 3201, state="open", head="d" * 40)
    elif arm in ("closed", "merged"):
        _pr(gh, 3201, state=arm)
    elif arm == "draft":
        _pr(gh, 3201, state="open", draft=True)
    elif arm == "short_head":
        head = HEAD[:12]
    elif arm == "unreadable":
        gh["prs"].clear()
    elif arm == "refused":
        gh["stamp"].update(posted=False, detail="REFUSED -- Prism P1 open at cccccccc")
    elif arm == "switch":
        from hermes_constants import get_hermes_home

        stop = get_hermes_home() / "state" / yes.APPROVE_STOP_FILE
        stop.parent.mkdir(parents=True, exist_ok=True)
        stop.write_text("", encoding="utf-8")
    res = ah.execute_verdict(entry, _verdict(entry, "approve", head=head))
    _assert_surfaced(res, entry, needle, "review")
    assert len(gh["stamps"]) == (1 if arm == "refused" else 0)
    assert ah.BoomerangWakeState().get_claim(entry["key"])["state"] != ah.STATE_TERMINAL


def test_approve_targets_a_pr_declared_only_in_handback_metadata(env, gh):
    """Prism e71991fc9a36: the claim's PR comes from the same handback evidence as dispatch (run metadata pr_url)."""
    from tests.gateway.test_kanban_boomerang_wake_dispatch import WORKER_SID

    _green(env, 3202)
    _pr(gh, 3202, state="open")
    tid = _card(env)
    _sub(tid)
    with kb.connect_closing() as conn, \
            kb.mutation_actor(session_ids=[WORKER_SID], profile="worker", surface="worker"):
        ok = kb.request_review(conn, tid, force=True, summary="Implementation and checks are ready",
                               reviewer="human:apollo",
                               metadata={"pr_url": f"https://github.com/{REPO}/pull/3202"})
    assert ok is True or (isinstance(ok, tuple) and ok[0]), ok
    _tick(env)
    entry = ah.BoomerangWakeState().get_claim(env["dispatched"][-1]["key"])
    assert entry["row"] == "own_repo_review_human" and entry["pr"] == f"{REPO}#3202", entry
    res = ah.execute_verdict(entry, _verdict(entry, "approve", head=HEAD))
    assert res["ok"] and res["action"] == "approve", res
    assert [s[2] for s in gh["stamps"]] == [f"{REPO}#3202"]


def test_approve_refused_because_the_pr_merged_still_reaches_the_owner(env, gh):
    """Prism 4b2446a7ac31: the PR merged mid-read, card still in review on human:apollo; the degraded approve goes
    through the merged-open surface path (delivered), like a child's own surface."""
    entry = _human_entry(env, gh)
    _pr(gh, 3201, state="merged")
    env["health"][(REPO, 3201)] = {"state": "merged", "merged": True, "failing": [], "head": HEAD}
    res = ah.execute_verdict(entry, _verdict(entry, "approve", head=HEAD))
    assert res["action"] == "surface" and res.get("surface") and not res.get("stale"), res
    assert res.get("merged") == f"{REPO}#3201", res
    assert ah.handback_row(entry, res)[1]["merged_open"] is True
    assert gh["stamps"] == []


def test_approve_is_refused_on_other_rows(env, gh):
    _pr(gh, 71)
    entry = _mechanical(env)
    res = ah.execute_verdict(entry, _verdict(entry, "approve", head=HEAD))
    assert not res["ok"] and res.get("refused") and gh["stamps"] == [], res


def test_default_stamp_parses_the_writer(monkeypatch, tmp_path):
    """The real seam: argv carries --by boomerang/operator --release; rc 0/3 = posted, rc 2 = the REFUSED line."""
    import subprocess

    script = tmp_path / "scripts" / "lib" / "operator_approve.py"
    script.parent.mkdir(parents=True)
    script.write_text("", encoding="utf-8")
    monkeypatch.setattr("hermes_constants.get_default_hermes_root", lambda: tmp_path)
    seen = {}

    def fake_run(argv, **kw):
        seen["argv"], seen["env"] = argv, kw.get("env") or {}
        return subprocess.CompletedProcess(argv, seen.get("rc", 0), seen.get("out", "BOARD=default\nRELEASE=merged\n"), "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setenv("HERMES_DELEGATED_CHILD_CONTEXT", "1")
    assert yes._default_stamp("t_x", HEAD, f"{REPO}#1", ["e1"], "deleg_1") == (True, "RELEASE=merged")
    argv = seen["argv"]
    assert argv[argv.index("--by") + 1] == "boomerang/operator" and "--release" in argv
    assert argv[argv.index("--head") + 1] == HEAD and argv[argv.index("--item") + 1] == "e1"
    assert "HERMES_DELEGATED_CHILD_CONTEXT" not in seen["env"]
    seen.update(rc=2, out="REFUSED -- open P1 a1b2\nBOARD=\nRELEASE=NOT-POSTED\n")
    assert yes._default_stamp("t_x", HEAD, f"{REPO}#1", [], "deleg_1") == (False, "REFUSED -- open P1 a1b2")
    seen.update(rc=3, out="BOARD=default\nRELEASE=held-by-label\n")
    assert yes._default_stamp("t_x", HEAD, f"{REPO}#1", [], "deleg_1") == (True, "RELEASE=held-by-label")


# --- Prism round 2 (abcae908) -----------------------------------------------------------------------------------

def test_a_merged_dependency_mention_is_not_the_cards_own_pr(env, gh):
    """Prism 3354b3de6e8c: prose is not provenance; #71's branch names another card, so the card has no PR."""
    _pr(gh, 71, head_ref="worker/t_11111111-dependency")
    entry = _mechanical(env, result=f"Dependency {REPO}#71 merged")
    res = ah.execute_verdict(entry, _verdict(entry, "complete", summary="dependency merged"))
    assert res.get("surface") and "no PR of its own" in res["degraded"], res
    assert _status(entry["task_id"]) == "blocked" and not _receipts(entry["task_id"])


def test_a_pr_declared_in_run_metadata_is_own_whatever_its_branch(env, gh):
    _pr(gh, 71, head_ref="feature/no-card-id")
    entry = _mechanical(env, result="done")
    with kb.connect_closing() as conn, kb.write_txn(conn):
        cur = conn.execute("INSERT INTO task_runs (task_id, profile, status, started_at, ended_at, metadata) "
                           "VALUES (?,?,?,?,?,?)", (entry["task_id"], "daedalus", "done", 1, 2,
                                                    json.dumps({"pr_url": f"https://github.com/{REPO}/pull/71"})))
        assert cur.rowcount == 1
    res = ah.execute_verdict(entry, _verdict(entry, "complete", summary="verified"))
    assert res["ok"] and res["action"] == "complete", res
    assert _status(entry["task_id"]) == "done"


def test_an_open_pr_in_the_childs_summary_surfaces_before_any_write(env, gh):
    """Prism 47b2e2074759: complete_task would route the card to review on an open PR in the summary."""
    _pr(gh, 71)
    _pr(gh, 90, state="open")
    entry = _mechanical(env, status="ready")
    res = ah.execute_verdict(entry, _verdict(entry, "complete", summary=f"verified; follow-up is {REPO}#90"))
    assert res.get("surface") and f"{REPO.lower()}#90 is open" in res["degraded"].lower(), res
    assert _status(entry["task_id"]) == "ready" and not _receipts(entry["task_id"])


def test_a_complete_that_the_kernel_routes_to_review_is_no_receipt(env, gh):
    """Prism 47b2e2074759: complete_task returned True but the card is in review -> surface, no complete receipt."""
    _pr(gh, 71)
    entry = _mechanical(env, status="ready")

    def routed(conn, tid, **kw):
        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET status='review' WHERE id=?", (tid,))
        return True

    env["monkeypatch"].setattr(kb, "complete_task", routed)
    res = ah.execute_verdict(entry, _verdict(entry, "complete", summary="verified"))
    assert res.get("surface") and "not done" in res["degraded"], res
    assert not [r for r in _receipts(entry["task_id"]) if r.get("action") == "complete"]


# --- Prism round 3 (bd36bf57) -----------------------------------------------------------------------------------

def test_an_open_pr_recorded_only_in_survivor_metadata_surfaces(env, gh):
    """Prism a4931117b696: survivor.refs / survivor.claims PRs are named (must be merged), never own."""
    _pr(gh, 71)
    _pr(gh, 90, state="open")
    entry = _mechanical(env, result="done")
    with kb.connect_closing() as conn, kb.write_txn(conn):
        conn.execute("INSERT INTO task_runs (task_id, profile, status, started_at, ended_at, metadata) "
                     "VALUES (?,?,?,?,?,?)", (entry["task_id"], "daedalus", "done", 1, 2, json.dumps(
                         {"pr_url": f"https://github.com/{REPO}/pull/71",
                          "survivor": {"refs": [{"pr": f"{REPO}#90"}]}})))
    res = ah.execute_verdict(entry, _verdict(entry, "complete", summary="verified"))
    assert res.get("surface") and f"{REPO.lower()}#90 is open" in res["degraded"].lower(), res
    assert _status(entry["task_id"]) == "blocked" and not _receipts(entry["task_id"])


def test_a_survivor_ref_alone_is_not_the_cards_own_pr(env, gh):
    _pr(gh, 71, head_ref="feature/no-card-id")
    entry = _mechanical(env, result="done")
    with kb.connect_closing() as conn, kb.write_txn(conn):
        conn.execute("INSERT INTO task_runs (task_id, profile, status, started_at, ended_at, metadata) "
                     "VALUES (?,?,?,?,?,?)", (entry["task_id"], "daedalus", "done", 1, 2, json.dumps(
                         {"survivor": {"claims": [{"pr": f"{REPO}#71"}]}})))
    res = ah.execute_verdict(entry, _verdict(entry, "complete", summary="verified"))
    assert res.get("surface") and "no PR of its own" in res["degraded"], res


def test_the_kernel_route_is_refused_before_any_write(env, gh):
    """Prism 47b2e2074759 (r3): the exact text complete_task gets is checked with the kernel's reader first; a route
    to review is a surface with the card untouched and complete_task never called."""
    _pr(gh, 71)
    entry = _mechanical(env, status="ready")
    seen: list = []
    env["monkeypatch"].setattr(yes, "kernel_open_fn",
                               lambda result, summary, md, tid: seen.append(summary) or [f"{REPO}#90"])
    called: list = []
    env["monkeypatch"].setattr(kb, "complete_task", lambda *a, **k: called.append(1) or True)
    res = ah.execute_verdict(entry, _verdict(entry, "complete", summary="verified"))
    assert res.get("surface") and "route the handoff to review" in res["degraded"], res
    assert seen and seen[0].startswith(ah.MARKER) and not called
    assert _status(entry["task_id"]) == "ready" and not _receipts(entry["task_id"])


def test_default_pr_read_is_pinned_to_github_com(monkeypatch):
    """Prism 74342424b7fd: a GH_HOST in the env must not answer the merge guard."""
    import subprocess as sp

    argv: list = []

    class P:
        returncode, stdout = 0, json.dumps({"state": "closed", "merged_at": "x", "draft": False,
                                            "head": {"sha": HEAD, "ref": "b"}, "merge_commit_sha": MERGE})

    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.setattr(sp, "run", lambda a, **k: argv.append(a) or P())
    pr = yes._default_pr_read(REPO, 71)
    assert argv[0][:4] == ["gh", "api", "--hostname", "github.com"], argv
    assert pr["state"] == "merged" and pr["merge_sha"] == MERGE
