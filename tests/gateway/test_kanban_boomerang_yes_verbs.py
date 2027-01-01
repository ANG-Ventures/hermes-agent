"""t_671c1ea1: the boomerang wake's executor-guarded "yes" verb.

``approve`` on own_repo_review_human: the executor (never the child) re-reads the PR (the ``pr_read_fn`` /
``stamp_fn`` seams of gateway/kanban_boomerang_yes.py); any failed check, writer refusal or exception is a
``surface`` naming it. ``complete`` on mechanical_wake / review_park_return / blocked_assess was CUT (Apollo
send-back 2026-12-07): those rows keep their table and refuse it. Real temp board + real claims through ``dispatch``
(the dispatch suite's fixture).
"""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from gateway import kanban_boomerang_wake as ah
from gateway import kanban_boomerang_yes as yes
from hermes_cli import kanban_db as kb

from tests.gateway.test_kanban_boomerang_wake_dispatch import (  # noqa: F401  (env is a fixture)
    REPO, WORKER_SID, _block, _card, _claimed_entry, _green, _handback, _human_handback, _park_return, _red,
    _resolved_retry, _run, _sub, _tick, _verdict, env,
)

HEAD = "c" * 40


@pytest.fixture
def gh(env):
    """PR state per (repo, n) for the approve guard, and the recorded stamps."""
    prs: dict = {}
    stamps: list = []
    stamp_answer: dict = {"posted": True, "detail": "RELEASE=merged"}
    mp = env["monkeypatch"]
    mp.setattr(yes, "pr_read_fn", lambda repo, n: prs.get((repo.lower(), int(n))))

    def fake_stamp(card, head, pr, items, batch_id, caught):
        stamps.append((card, head, pr, items, batch_id, caught))
        return stamp_answer["posted"], stamp_answer["detail"]

    mp.setattr(yes, "stamp_fn", fake_stamp)
    return {"prs": prs, "stamps": stamps, "stamp": stamp_answer}


def _pr(gh, n, state="open", head=HEAD, draft=False, repo=REPO):
    gh["prs"][(repo.lower(), n)] = {"state": state, "draft": draft, "head": head}


def _receipts(tid) -> list:
    with kb.connect_closing() as conn:
        return [e.payload for e in kb.list_events(conn, tid) if e.kind == ah.RECEIPT_KIND]


def _status(tid) -> str:
    with kb.connect_closing() as conn:
        return kb.get_task(conn, tid).status


def _assert_surfaced(res, entry, needle, status):
    assert res["action"] == "surface" and res.get("surface") and not res.get("stale"), res
    assert needle in res["degraded"] and needle in res["detail"], res
    assert _status(entry["task_id"]) == status
    assert not [r for r in _receipts(entry["task_id"]) if r.get("action") != "surface"]


# --- complete stays off the three rows ------------------------------------------------------------------------

@pytest.mark.parametrize("row", ["mechanical_wake", "review_park_return", "blocked_assess"])
def test_complete_is_not_in_the_table_for_the_cut_rows(row):
    """Send-back ruling: complete must route through the closer's own decision; cut from this change."""
    assert "complete" not in ah.ALLOWED[row]
    assert not hasattr(yes, "complete_refusal") and not hasattr(yes, "COMPLETE_ROWS")


def test_complete_on_a_blocked_assess_claim_is_refused_with_no_write(env, gh):
    tid = _card(env)
    _sub(tid)
    _block(tid)
    _tick(env)
    entry = env["dispatched"][-1]
    assert entry["row"] == "blocked_assess", entry
    res = ah.execute_verdict(entry, _verdict(entry, "complete", summary="blocker PR merged"))
    assert not res["ok"] and res.get("refused"), res
    assert _status(tid) == "blocked" and not _receipts(tid)


def test_blocked_assess_retry_unblocks_today(env, gh):
    """Card item 2: a proven retry on a blocked card already unblocks it (kb.unblock_task); not surface."""
    tid = _card(env)
    _sub(tid)
    _block(tid)
    _tick(env)
    entry = env["dispatched"][-1]
    _run(env, entry, "completed", _resolved_retry(entry))
    assert ah.BoomerangWakeState().get_claim(entry["key"])["outcome"] == "retry"
    assert _status(tid) not in ("blocked", "done"), _status(tid)


# --- approve ----------------------------------------------------------------------------------------------------

def _human_entry(env, gh, pr=3201, head=HEAD):
    _green(env, pr, head)
    _pr(gh, pr, head=head)
    tid = _card(env)
    _sub(tid)
    _human_handback(tid, pr)
    _tick(env)
    entry = ah.BoomerangWakeState().get_claim(env["dispatched"][-1]["key"])
    assert entry["row"] == "own_repo_review_human" and entry["pr"] == f"{REPO}#{pr}", entry
    return entry


def test_approve_posts_one_stamp_and_a_receipt_card_stays_in_review(env, gh):
    entry = _human_entry(env, gh)
    res = ah.execute_verdict(entry, _verdict(entry, "approve", caught="nothing", head=HEAD, summary="read passes"))
    assert res["ok"] and res["action"] == "approve", res
    assert gh["stamps"] == [(entry["task_id"], HEAD, f"{REPO}#3201", ["pytest -q: 3 passed"], entry["delegation_id"],
                             "nothing")]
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
        _pr(gh, 3201, head="d" * 40)
    elif arm in ("closed", "merged"):
        _pr(gh, 3201, state=arm)
    elif arm == "draft":
        _pr(gh, 3201, draft=True)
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
    res = ah.execute_verdict(entry, _verdict(entry, "approve", caught="nothing", head=head))
    _assert_surfaced(res, entry, needle, "review")
    assert len(gh["stamps"]) == (1 if arm == "refused" else 0)
    assert ah.BoomerangWakeState().get_claim(entry["key"])["state"] != ah.STATE_TERMINAL


def test_the_approve_brief_asks_what_the_read_caught(env, gh):
    """t_787a0c6c: the child is asked for the field the executor refuses an approve without."""
    goal = ah.build_goal(_human_entry(env, gh))
    assert '"caught": "nothing"' in goal and "neither Prism nor CI had reported" in goal
    assert '"caught"' in ah._review_human_brief({"task_id": "t_x"})   # noqa: SLF001
    assert '"caught"' not in ah.build_goal({"delegation_id": "d", "verdict_nonce": "a", "task_id": "t_x",
                                            "row": "blocked_assess"})


def test_what_the_read_caught_reaches_the_stamp_as_one_line(env, gh):
    entry = _human_entry(env, gh)
    res = ah.execute_verdict(entry, _verdict(entry, "approve", head=HEAD, caught=" the undo line\n names no file "))
    assert res["ok"] and res["action"] == "approve", res
    assert [s[5] for s in gh["stamps"]] == ["the undo line names no file"]


@pytest.mark.parametrize("extra", [{}, {"caught": None}, {"caught": "  "}, {"caught": ["nothing"]}])
def test_an_approve_that_does_not_say_what_it_caught_surfaces(env, gh, extra):
    """Never stamped with a guessed "nothing": the owner gets the read, and the line names the missing field."""
    entry = _human_entry(env, gh)
    res = ah.execute_verdict(entry, _verdict(entry, "approve", head=HEAD, **extra))
    _assert_surfaced(res, entry, "no `caught` field", "review")
    assert gh["stamps"] == []


def test_approve_targets_a_pr_declared_only_in_handback_metadata(env, gh):
    """Prism e71991fc9a36: the claim's PR comes from the same handback evidence as dispatch (run metadata pr_url)."""
    from tests.gateway.test_kanban_boomerang_wake_dispatch import WORKER_SID

    _green(env, 3202)
    _pr(gh, 3202)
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
    res = ah.execute_verdict(entry, _verdict(entry, "approve", caught="nothing", head=HEAD))
    assert res["ok"] and res["action"] == "approve", res
    assert [s[2] for s in gh["stamps"]] == [f"{REPO}#3202"]


def test_approve_refused_because_the_pr_merged_still_reaches_the_owner(env, gh):
    """Prism 4b2446a7ac31: the PR merged mid-read, card still in review on human:apollo; the degraded approve goes
    through the merged-open surface path (delivered), like a child's own surface."""
    entry = _human_entry(env, gh)
    _pr(gh, 3201, state="merged")
    env["health"][(REPO, 3201)] = {"state": "merged", "merged": True, "failing": [], "head": HEAD}
    res = ah.execute_verdict(entry, _verdict(entry, "approve", caught="nothing", head=HEAD))
    assert res["action"] == "surface" and res.get("surface") and not res.get("stale"), res
    assert res.get("merged") == f"{REPO}#3201", res
    assert ah.handback_row(entry, res)[1]["merged_open"] is True
    assert gh["stamps"] == []


def test_approve_is_refused_on_other_rows(env, gh):
    tid = _card(env)
    _handback(tid, 3120)
    entry = _claimed_entry(env, tid, row="own_repo_review_red", kind="review_requested")
    res = ah.execute_verdict(entry, _verdict(entry, "approve", caught="nothing", head=HEAD))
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
    assert yes._default_stamp("t_x", HEAD, f"{REPO}#1", ["e1"], "deleg_1", "nothing") == (True, "RELEASE=merged")
    argv = seen["argv"]
    assert argv[argv.index("--by") + 1] == "boomerang/operator" and "--release" in argv
    assert argv[argv.index("--head") + 1] == HEAD and argv[argv.index("--item") + 1] == "e1"
    assert "--caught=nothing" in argv
    assert "HERMES_DELEGATED_CHILD_CONTEXT" not in seen["env"]
    seen.update(rc=2, out="REFUSED -- open P1 a1b2\nBOARD=\nRELEASE=NOT-POSTED\n")
    assert yes._default_stamp("t_x", HEAD, f"{REPO}#1", [], "deleg_1", "nothing") == (
        False, "REFUSED -- open P1 a1b2")
    seen.update(rc=3, out="BOARD=default\nRELEASE=held-by-label\n")
    assert yes._default_stamp("t_x", HEAD, f"{REPO}#1", [], "deleg_1", "nothing") == (True, "RELEASE=held-by-label")
    assert argv[argv.index("--batch-id") + 1] == "deleg_1"   # the writer's read gate skips exactly this claim
    late = "REFUSED-LATE -- SENDBACK re-read of t_x failed after the post (OSError: x); the APPROVE is on the card"
    seen.update(rc=2, out=f"{late}\nBOARD=default\nRELEASE=REFUSED-LATE\n")
    assert yes._default_stamp("t_x", HEAD, f"{REPO}#1", [], "deleg_1", "nothing") == ("late", late)


# --- send-back round (Apollo 2026-12-07, outside read P1-P6) ---------------------------------------------------

def test_approve_guard_exception_surfaces_and_never_escapes(env, gh):
    """P5: an exception inside the approve guard is a surface naming it, no stamp, no receipt."""
    entry = _human_entry(env, gh)

    def boom(repo, n):
        raise OSError("gh exploded")

    env["monkeypatch"].setattr(yes, "pr_read_fn", boom)
    res = ah.execute_verdict(entry, _verdict(entry, "approve", caught="nothing", head=HEAD))
    _assert_surfaced(res, entry, "approve guard failed: OSError: gh exploded", "review")
    assert gh["stamps"] == []


def test_approve_writer_exception_surfaces_not_the_attempted_action(env, gh):
    """P5: an exception on the write path returns surface, never ``action: approve``."""
    entry = _human_entry(env, gh)

    def boom(*a, **k):
        raise RuntimeError("writer wiring broke")

    env["monkeypatch"].setattr(yes, "stamp", boom)
    res = ah.execute_verdict(entry, _verdict(entry, "approve", caught="nothing", head=HEAD))
    _assert_surfaced(res, entry, "write failed: RuntimeError: writer wiring broke", "review")



def _connect_fails_in_the_executor(env):
    """kb.connect raises OperationalError for the executor's own connection only (other board reads are real)."""
    import sqlite3
    import sys

    real = kb.connect

    def connect(*a, **k):
        caller = sys._getframe(1)
        if caller.f_code.co_name == "on_board":
            caller = caller.f_back
        if caller.f_code.co_name in ("execute_verdict", "_execute_verdict"):
            raise sqlite3.OperationalError("database is locked")
        return real(*a, **k)
    env["monkeypatch"].setattr(kb, "connect", connect)


def test_an_operational_error_at_connect_on_a_valid_approve_surfaces(env, gh):
    """read749b Q2.4: kb.connect raising on a valid approve is a surface naming it; nothing escapes, no stamp."""
    entry = _human_entry(env, gh)
    _connect_fails_in_the_executor(env)
    res = ah.execute_verdict(entry, _verdict(entry, "approve", caught="nothing", head=HEAD))
    assert res["action"] == "surface" and res.get("surface") and not res["ok"], res
    assert "OperationalError: database is locked" in res["degraded"] and "OperationalError" in res["detail"]
    assert gh["stamps"] == [] and _receipts(entry["task_id"]) == [] and _status(entry["task_id"]) == "review"


def test_an_operational_error_at_connect_never_escapes_run_entry_and_keeps_the_wake(env, gh):
    """Through the real run_entry: the claim ends terminal ``surfaced`` with the owner's turn pending/delivered."""
    entry = _human_entry(env, gh)
    _connect_fails_in_the_executor(env)
    _run(env, entry, "completed", _verdict(entry, "approve", caught="nothing", head=HEAD))
    claim = ah.BoomerangWakeState().get_claim(entry["key"])
    assert claim["state"] == ah.STATE_TERMINAL and claim["outcome"] == "surfaced", claim
    assert claim.get("resurfaced") is True
    assert gh["stamps"] == []

def test_a_stamp_refused_late_surfaces_as_posted_then_refused(env, gh):
    """P5: writer rc 2 REFUSED-LATE after the post: the stamp IS on the card; the surface line says so."""
    entry = _human_entry(env, gh)
    gh["stamp"].update(posted="late", detail="REFUSED-LATE -- SENDBACK s1 committed after this stamp read the card")
    res = ah.execute_verdict(entry, _verdict(entry, "approve", caught="nothing", head=HEAD))
    _assert_surfaced(res, entry, "stamp posted then refused late; operator check", "review")
    assert "REFUSED-LATE -- SENDBACK s1" in res["degraded"] and len(gh["stamps"]) == 1


def test_an_unreadable_stop_file_disables_approve(env, gh, monkeypatch):
    """P5: a stop-file read error means DISABLED (fail closed), not enabled."""
    entry = _human_entry(env, gh)
    real_stat = os.stat

    def stat(path, *a, **k):
        if str(path).endswith(yes.APPROVE_STOP_FILE):
            raise PermissionError("denied")
        return real_stat(path, *a, **k)

    monkeypatch.setattr(yes.os, "stat", stat)
    res = ah.execute_verdict(entry, _verdict(entry, "approve", caught="nothing", head=HEAD))
    _assert_surfaced(res, entry, "approve disabled", "review")
    assert gh["stamps"] == []


def test_stop_file_absent_is_enabled_present_is_disabled(env):
    from hermes_constants import get_hermes_home

    assert yes._stop(yes.APPROVE_STOP_FILE) is False
    stop = get_hermes_home() / "state" / yes.APPROVE_STOP_FILE
    stop.parent.mkdir(parents=True, exist_ok=True)
    stop.write_text("", encoding="utf-8")
    assert yes._stop(yes.APPROVE_STOP_FILE) is True


def test_red_redispatch_on_a_metadata_only_pr_with_an_unchanged_head_still_executes(env, gh):
    """P6 ruling: metadata ``pr_url`` now pins the PR head for the moved-check; an unchanged head still executes."""
    _red(env, 3203, head="a" * 40)
    tid = _card(env)
    _sub(tid)
    with kb.connect_closing() as conn, \
            kb.mutation_actor(session_ids=[WORKER_SID], profile="worker", surface="worker"):
        kb.request_review(conn, tid, force=True, summary="Implementation and checks are ready",
                          metadata={"pr_url": f"https://github.com/{REPO}/pull/3203"})
    entry = _claimed_entry(env, tid, row="own_repo_review_red", kind="review_requested")
    assert (entry.get("pr"), entry.get("head")) == (f"{REPO}#3203", "a" * 40), entry
    res = ah.execute_verdict(entry, _verdict(entry, "redispatch", summary="lint red is ours"))
    assert res["ok"] and res["action"] == "redispatch", res
    assert _status(tid) == "ready"


def _home_operator_approve(monkeypatch):
    """hermes-home's writer module, for the cross-repo read-gate test: BOOMERANG_HOME_CHECKOUT, else the default
    root. None (skip) when neither has a writer whose read_gate knows the executor's own claim. Its lib dirs stay on
    sys.path for the test (read_gate imports its siblings lazily)."""
    import importlib.util
    import inspect

    from hermes_constants import get_default_hermes_root

    for root in (os.environ.get("BOOMERANG_HOME_CHECKOUT"), str(get_default_hermes_root())):
        lib = Path(root or "/nonexistent") / "scripts" / "lib"
        if not (lib / "operator_approve.py").is_file():
            continue
        with monkeypatch.context() as m:
            m.syspath_prepend(str(lib.parent))
            m.syspath_prepend(str(lib))
            try:
                spec = importlib.util.spec_from_file_location("_home_operator_approve", lib / "operator_approve.py")
                mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(mod)
            except Exception:   # noqa: BLE001
                continue
        if "own" in inspect.signature(mod.read_gate).parameters:
            monkeypatch.syspath_prepend(str(lib.parent))
            monkeypatch.syspath_prepend(str(lib))
            return mod
    return None


def test_cross_repo_the_writers_read_gate_skips_only_the_executors_own_claim(env, gh, tmp_path):
    """P6 blocker: the gateway saves its claim ``executing`` before it runs the writer; the writer's REAL read gate,
    over the REAL claim file this gateway wrote, must skip exactly that delegation (the --batch-id the executor
    passes) and still count every other open claim on the card."""
    oa = _home_operator_approve(env["monkeypatch"])
    if oa is None:
        pytest.skip("no hermes-home checkout with read_gate(own=) (set BOOMERANG_HOME_CHECKOUT)")
    entry = _human_entry(env, gh)
    seen: dict = {}

    def gate_at_write_time(card, head, pr, items, batch_id, caught):
        claims = ah.BoomerangWakeState().claims()
        assert claims[entry["key"]]["state"] == ah.STATE_EXECUTING   # the executor's own claim, right now
        env["monkeypatch"].setattr(oa, "WAKE_STATE", str(ah.BoomerangWakeState().path))
        board_db = str(tmp_path / "no-board.db")
        seen["own"] = oa.read_gate(board_db, card, head=head, own=batch_id)
        seen["none"] = oa.read_gate(board_db, card, head=head)
        seen["other"] = oa.read_gate(board_db, card, head=head, own="deleg_someone_else")
        return True, "RELEASE=merged"

    env["monkeypatch"].setattr(yes, "stamp_fn", gate_at_write_time)
    res = ah.execute_verdict(entry, _verdict(entry, "approve", caught="nothing", head=HEAD))
    assert res["ok"] and res["action"] == "approve", res
    assert seen["own"][0] is None, seen
    assert seen["none"][0] and "still running" in seen["none"][0] and entry["delegation_id"] in seen["none"][0]
    assert seen["other"][0] and "still running" in seen["other"][0], seen


def test_default_pr_read_is_pinned_to_github_com(monkeypatch):
    """Prism 74342424b7fd: a GH_HOST in the env must not answer the merge guard."""
    import subprocess as sp

    argv: list = []

    class P:
        returncode, stdout = 0, json.dumps({"state": "closed", "merged_at": "x", "draft": False,
                                            "head": {"sha": HEAD, "ref": "b"}, "merge_commit_sha": "e" * 40})

    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.setattr(sp, "run", lambda a, **k: argv.append(a) or P())
    pr = yes._default_pr_read(REPO, 71)
    assert argv[0][:4] == ["gh", "api", "--hostname", "github.com"], argv
    assert pr["state"] == "merged" and pr["head"] == HEAD
