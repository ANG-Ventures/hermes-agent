"""t_12401145: a merge-hold ``draft_ok`` sets a ledger hold, marks the PR ready and routes to review, not done."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_draft_merge_hold as mh
from hermes_cli import kanban_open_pr as op
from hermes_cli import kanban_pr_freshness as fr
from hermes_cli import kanban_pr_intent

PR_URL = "https://github.com/o/r/pull/5"
HEAD = "a" * 40
REASON = "card rails: PR only, merge hold; Apollo lands"
HOLDER = "_review-hold"


@pytest.fixture(autouse=True)
def _fixture_owner_is_fleet(monkeypatch):
    monkeypatch.setattr(op, "FLEET_OWNERS", op.FLEET_OWNERS | {"o"})


def _gh(*args):
    path = args[-1] if not args[0].startswith("-") else args[2]
    if path.endswith("/pulls/5"):
        return {"draft": True, "head": {"sha": HEAD, "ref": "someone/branch"}, "base": {"ref": "main"},
                "mergeable_state": "clean"}
    if "/compare/" in path:
        return {"behind_by": 0, "ahead_by": 1}
    return None


@pytest.fixture
def board(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    monkeypatch.setattr(op, "_default_query", lambda: (lambda repo, n: {"state": "OPEN"}))
    monkeypatch.setattr(fr, "_default_gh", lambda: _gh)
    monkeypatch.setattr(fr, "spawn_evaluate", lambda *a: "/tmp/log")
    monkeypatch.setattr(kb, "configured_review_hold_assignee", lambda: HOLDER)
    monkeypatch.setattr(kb, "configured_review_assignee", lambda: "human:apollo")
    return home


@pytest.fixture
def calls(monkeypatch):
    """Ordered record of hold writes and ready flips; ``fail`` makes either fail."""
    log: list = []
    fail: dict = {}

    def hold(repo, number, why, by):
        log.append(("hold", repo, number, why, by))
        if fail.get("hold"):
            raise RuntimeError("label add: `hold` not on o/r#5 after the POST")

    def ready(repo, number):
        log.append(("ready", repo, number))
        return fail.get("ready", 0)

    monkeypatch.setattr(mh, "_default_hold", lambda: hold)
    monkeypatch.setattr(fr, "_default_ready", lambda: ready)
    return log, fail


def _claimed(conn):
    tid = kb.create_task(conn, title="slice", assignee="worker")
    kb.claim_task(conn, tid)
    run = conn.execute("SELECT current_run_id FROM tasks WHERE id=?", (tid,)).fetchone()[0]
    return tid, run


def _row(conn, tid):
    return conn.execute("SELECT status, assignee FROM tasks WHERE id=?", (tid,)).fetchone()


def _events(conn, tid, kind):
    return [json.loads(r["payload"]) if r["payload"] else None for r in conn.execute(
        "SELECT payload FROM task_events WHERE task_id=? AND kind=? ORDER BY id", (tid, kind))]


def _complete(conn, tid, run, **kw):
    return kb.complete_task(conn, tid, summary=f"done {PR_URL}", metadata={"pr_url": PR_URL},
                            expected_run_id=run, draft_ok=REASON, **kw)


def test_merge_hold_sets_hold_then_ready_and_routes_to_review_hold(board, calls):
    log, _ = calls
    with kb.connect() as conn:
        tid, run = _claimed(conn)
        assert _complete(conn, tid, run) is True
        row = _row(conn, tid)
        assert (row["status"], row["assignee"]) == ("review", HOLDER)
        assert log == [("hold", "o/r", 5, REASON, f"worker run {run} ({tid})"), ("ready", "o/r", 5)]
        ev = _events(conn, tid, "completion_draft_override")[0]
        assert ev["kind"] == "merge_hold" and ev["merge_hold"]["o/r#5"]["ok"] is True
        assert _events(conn, tid, "completion_routed_to_review")[0]["open_prs"] == ["o/r#5"]
        meta = kb.latest_run(conn, tid).metadata
        assert meta["draft_merge_hold"]["o/r#5"]["hold"] == "set"
        assert "merge hold set (pr_hold ledger) and marked ready" in kb.latest_run(conn, tid).summary


def test_keep_draft_is_todays_override_for_the_operator(board, calls):
    """The operator-only form (no worker run id): keep_draft closes done, as before."""
    log, _ = calls
    with kb.connect() as conn:
        tid, run = _claimed(conn)
        assert kb.complete_task(conn, tid, summary=f"done {PR_URL}", metadata={"pr_url": PR_URL},
                                draft_ok=REASON, draft_kind="keep_draft", force=True) is True
        assert _row(conn, tid)["status"] == "done"
        assert log == []
        assert _events(conn, tid, "completion_draft_override") == [
            {"prs": ["o/r#5"], "reason": REASON, "kind": "keep_draft"}]


# The three handbacks of 2026-12-21 that read `done` with their own PR still draft (board default).
TONIGHT = [
    ("t_c3926bf4", "ANG-Ventures/lab-gate#190",
     "The card's done-when asks for a DRAFT PR that the operator marks ready; it is left draft on purpose."),
    ("t_4fe3c0fe", "ANG-Ventures/lab-gate#191",
     "Card body requires a DRAFT PR (\"keep it draft\"); operator lands in order relay seed, lab-mode, forwarder."),
    ("t_df0f30c0", "ANG-Ventures/hermes-home#18958",
     "The card says keep the PR draft until the operator marks it ready (landing order: relay seed, then "
     "lab-mode, then this)."),
]


@pytest.mark.parametrize("card,pr,reason", TONIGHT, ids=[c for c, _, _ in TONIGHT])
def test_worker_keep_draft_on_its_own_pr_goes_to_review_never_done(board, calls, monkeypatch, card, pr, reason):
    """RED ON BASE: done. A worker's keep_draft on its OWN draft leaves the card in review with the human, the
    draft named; no hold, no ready flip."""
    repo, _, num = pr.rpartition("#")
    url = f"https://github.com/{repo}/pull/{num}"
    monkeypatch.setattr(op, "FLEET_OWNERS", op.FLEET_OWNERS | {"ANG-Ventures"})

    def gh(*args):
        path = args[-1] if not args[0].startswith("-") else args[2]
        if path.endswith(f"/pulls/{num}"):
            return {"draft": True, "head": {"sha": HEAD, "ref": "someone/branch"}, "base": {"ref": "main"},
                    "mergeable_state": "clean"}
        return {"behind_by": 0, "ahead_by": 1} if "/compare/" in path else None

    monkeypatch.setattr(fr, "_default_gh", lambda: gh)
    log, _ = calls
    with kb.connect() as conn:
        tid, run = _claimed(conn)
        assert kb.complete_task(conn, tid, summary=f"Test · verified: draft PR {url}", metadata={"pr_url": url},
                                expected_run_id=run, draft_ok=reason, draft_kind="keep_draft") is True
        row = _row(conn, tid)
        assert (row["status"], row["assignee"]) == ("review", "human:apollo")
        assert log == []
        ev = _events(conn, tid, "completion_draft_override")[0]
        assert ev["kind"] == "keep_draft" and ev["worker_review"] == [pr]
        assert _events(conn, tid, "completion_routed_to_review")[0]["open_prs"] == [pr]
        assert f"still DRAFT (worker draft_ok, operator marks ready or closes): {pr}" in \
            kb.latest_run(conn, tid).summary
        # Prism 17461ce9ac2c: the review_requested event (what the notification reads) carries the draft line.
        assert f"still DRAFT (worker draft_ok, operator marks ready or closes): {pr}" in \
            _events(conn, tid, "review_requested")[0]["summary"]


def test_worker_keep_draft_owned_by_branch_after_a_failed_first_read_goes_to_review(board, calls, monkeypatch):
    """Prism 759df257d672. RED ON 5f784287: done. The PR is named only in prose, the first state read fails
    (unverified, so ownership is not established there) and the freshness read returns a draft whose head branch
    names THIS card: that second read establishes ownership, the card goes to review with the draft named."""
    def flaky(repo, n):
        raise RuntimeError("gh: timed out")

    monkeypatch.setattr(op, "_default_query", lambda: flaky)
    log, _ = calls
    with kb.connect() as conn:
        tid, run = _claimed(conn)

        def gh(*args):
            path = args[-1] if not args[0].startswith("-") else args[2]
            if path.endswith("/pulls/5"):
                return {"draft": True, "head": {"sha": HEAD, "ref": f"worker/{tid}-fix"}, "base": {"ref": "main"},
                        "mergeable_state": "clean"}
            return {"behind_by": 0, "ahead_by": 1} if "/compare/" in path else None

        monkeypatch.setattr(fr, "_default_gh", lambda: gh)
        assert kb.complete_task(conn, tid, summary=f"Test · verified: draft {PR_URL}", expected_run_id=run,
                                draft_ok=REASON, draft_kind="keep_draft") is True
        row = _row(conn, tid)
        assert (row["status"], row["assignee"]) == ("review", "human:apollo")
        assert log == []
        assert _events(conn, tid, "completion_draft_override")[0]["worker_review"] == ["o/r#5"]
        # Prism 3fe1617ce03d: the freshness-proven draft is persisted as OWN, so archive/closed-unmerged gate on it.
        assert kb.latest_run(conn, tid).metadata["own_prs"] == ["o/r#5"]
        assert kb._routed_own_prs(conn, tid, routed_only=True) == ["o/r#5"]


@pytest.mark.parametrize("first_read_fails", [True, False], ids=["draft_owned", "branch_owned"])
def test_own_draft_outside_the_route_is_not_recorded_as_own(board, calls, monkeypatch, first_read_fails):
    """t_5076c217: own_prs takes a branch-proven ref only when it routes. The operator's keep_draft drops this card's
    draft o/r#5 from the route while o/r#6 keeps it open, so #5 is recorded neither way its ownership was proven."""
    with kb.connect() as conn:
        tid, _ = _claimed(conn)
        ref = f"worker/{tid}-fix"

        def query(repo, n):
            if n == 5 and first_read_fails:
                raise RuntimeError("gh: timed out")
            return {"state": "OPEN", "head_ref": ref if n == 5 else "someone/branch"}

        def gh(*args):
            path = args[-1] if not args[0].startswith("-") else args[2]
            if "/pulls/" in path:
                own = path.endswith("/pulls/5")
                return {"state": "open", "draft": own, "head": {"sha": HEAD, "ref": ref if own else "someone/branch"},
                        "base": {"ref": "main"}, "mergeable_state": "clean"}
            return {"behind_by": 0, "ahead_by": 1} if "/compare/" in path else None

        seen = []
        real = fr.check
        monkeypatch.setattr(fr, "check", lambda *a, **kw: seen.append(real(*a, **kw)) or seen[-1])
        monkeypatch.setattr(op, "_default_query", lambda: query)
        monkeypatch.setattr(fr, "_default_gh", lambda: gh)
        assert kb.complete_task(conn, tid, summary=f"done {PR_URL} and https://github.com/o/r/pull/6",
                                draft_ok=REASON, draft_kind="keep_draft", force=True) is True
        assert seen[0]["draft_owned"] == ["o/r#5"]
        meta = kb.latest_run(conn, tid).metadata
        assert meta["auto_routed_open_prs"] == ["o/r#6"]
        assert meta["own_prs"] == []


def test_declared_merged_pr_does_not_hide_a_prose_draft_whose_first_read_failed(board, calls, monkeypatch):
    """Prism 3fe1617ce03d (round 3). RED ON 802ec581: done. The worker declares merged o/r#4 in pr_url and names
    its own draft o/r#5 only in prose; the first read of #5 times out. Declared refs used to drop the unverified
    prose ref before any ownership read. One head-branch read now proves #5 is this card's: it routes and is OWN."""
    def query(repo, n):
        if n == 5:
            raise RuntimeError("gh: timed out")
        return {"state": "MERGED"}

    monkeypatch.setattr(op, "_default_query", lambda: query)
    log, _ = calls
    with kb.connect() as conn:
        tid, run = _claimed(conn)

        def gh(*args):
            path = args[-1] if not args[0].startswith("-") else args[2]
            if path.endswith("/pulls/5"):
                return {"state": "open", "draft": True, "head": {"sha": HEAD, "ref": f"worker/{tid}-fix"},
                        "base": {"ref": "main"}, "mergeable_state": "clean"}
            return {"behind_by": 0, "ahead_by": 1} if "/compare/" in path else None

        monkeypatch.setattr(fr, "_default_gh", lambda: gh)
        assert kb.complete_task(conn, tid, summary=f"Test · verified: draft {PR_URL}", expected_run_id=run,
                                metadata={"pr_url": "https://github.com/o/r/pull/4"},
                                draft_ok=REASON, draft_kind="keep_draft") is True
        row = _row(conn, tid)
        assert (row["status"], row["assignee"]) == ("review", "human:apollo")
        assert log == []
        assert _events(conn, tid, "completion_draft_override")[0]["worker_review"] == ["o/r#5"]
        assert "o/r#5" in kb.latest_run(conn, tid).metadata["own_prs"]


def test_declared_pr_still_drops_a_failed_prose_ref_on_another_branch(board, calls, monkeypatch):
    """The retry only adds a ref its head branch proves: a foreign branch stays a mention, the card closes done."""
    def query(repo, n):
        if n == 5:
            raise RuntimeError("gh: timed out")
        return {"state": "MERGED"}

    monkeypatch.setattr(op, "_default_query", lambda: query)
    with kb.connect() as conn:
        tid, run = _claimed(conn)
        assert kb.complete_task(conn, tid, summary=f"Test · verified: see {PR_URL}", expected_run_id=run,
                                metadata={"pr_url": "https://github.com/o/r/pull/4"}) is True
        assert _row(conn, tid)["status"] == "done"


def test_worker_keep_draft_wins_over_an_unchanged_head_send_back(board, calls, monkeypatch):
    """Prism 7185adfad1ae. RED ON 5f784287: back to ready with "no new head". Precedence: the worker's own
    still-draft PR is a decision only the operator can make, so it reaches the human even when the head is the
    one the reviewer sent back; the unchanged-head bounce (push changes) does not apply to it."""
    from hermes_cli import kanban_handback_new_head as nh
    monkeypatch.setattr(nh, "verdict", lambda conn, task_id, refs, **kw: {
        "seen": HEAD, "reason": "unchanged", "prs": {"o/r#5": "unchanged"}, "heads": {"o/r#5": HEAD}})
    log, _ = calls
    with kb.connect() as conn:
        tid, run = _claimed(conn)
        assert _complete(conn, tid, run, draft_kind="keep_draft") is True
        row = _row(conn, tid)
        assert (row["status"], row["assignee"]) == ("review", "human:apollo")
        assert log == []
        assert _events(conn, tid, "completion_draft_override")[0]["worker_review"] == ["o/r#5"]
        assert _events(conn, tid, nh.EVENT) == []
        assert kb.latest_run(conn, tid).metadata["no_new_head_superseded"] == {
            "by": "worker_review", "prs": ["o/r#5"], "seen": HEAD}


def test_kill_switch_restores_done(board, calls, monkeypatch):
    monkeypatch.setenv("KANBAN_DRAFT_MERGE_HOLD", "0")
    log, _ = calls
    with kb.connect() as conn:
        tid, run = _claimed(conn)
        assert _complete(conn, tid, run) is True
        assert _row(conn, tid)["status"] == "done" and log == []


def test_prose_mention_only_keeps_todays_override(board, calls):
    log, _ = calls
    with kb.connect() as conn:
        tid, run = _claimed(conn)
        assert kb.complete_task(conn, tid, summary=f"see {PR_URL}", expected_run_id=run,
                                draft_ok=REASON) is True
        assert _row(conn, tid)["status"] == "done" and log == []


def test_hold_failure_never_flips_and_goes_to_the_human(board, calls):
    log, fail = calls
    fail["hold"] = True
    with kb.connect() as conn:
        tid, run = _claimed(conn)
        assert _complete(conn, tid, run) is True
        row = _row(conn, tid)
        assert (row["status"], row["assignee"]) == ("review", "human:apollo")
        assert [c[0] for c in log] == ["hold"]          # no ready flip without a hold
        res = _events(conn, tid, "completion_draft_override")[0]["merge_hold"]["o/r#5"]
        assert res["ok"] is False and res["hold"].startswith("failed:")


def test_ready_refused_stays_draft_and_goes_to_the_human(board, calls):
    log, fail = calls
    fail["ready"] = 21
    with kb.connect() as conn:
        tid, run = _claimed(conn)
        assert _complete(conn, tid, run) is True
        row = _row(conn, tid)
        assert (row["status"], row["assignee"]) == ("review", "human:apollo")
        assert "ready flip failed (ace_gate rc=21)" in kb.latest_run(conn, tid).summary


def test_invalid_draft_kind_refused_before_any_mutation(board, calls):
    log, _ = calls
    with kb.connect() as conn:
        tid, run = _claimed(conn)
        with pytest.raises(ValueError):
            _complete(conn, tid, run, draft_kind="stacked")
        assert _row(conn, tid)["status"] == "running" and log == []
        assert _events(conn, tid, "completion_draft_override") == []


def test_no_hold_writer_fails_toward_draft(monkeypatch):
    monkeypatch.setattr(mh, "_default_hold", lambda: None)
    flips = []
    out = mh.apply(["o/r#5"], why="w", by="b", ready=lambda r, n: flips.append(n) or 0)
    assert out["o/r#5"]["ok"] is False and flips == []


def test_replay_route():
    own = {"o/r#5"}
    assert mh.replay_route({"prs": ["o/r#5"], "reason": "merge hold"}, own) == "review"
    assert mh.replay_route({"prs": ["o/r#5"], "reason": "x", "kind": "keep_draft"}, own) == "done"
    assert mh.replay_route({"prs": ["o/r#6"], "reason": "x"}, own) == "done"
    assert mh.replay_route({"prs": ["o/r#5"], "reason": "x", "held": {"o/r#5": "re-drafted"}}, own) == "done"


def test_cli_draft_kind_flag(board, calls):
    import argparse, contextlib, io, shlex
    from hermes_cli import kanban as kc
    log, _ = calls
    with kb.connect() as conn:
        tid, _ = _claimed(conn)
    wrap = argparse.ArgumentParser(prog="wrap", add_help=False)
    parser = kc.build_parser(wrap.add_subparsers(dest="_top"))
    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
        rc = kc.kanban_command(parser.parse_args(shlex.split(
            f"complete {tid} --summary 'done {PR_URL}' --metadata '{{\"pr_url\": \"{PR_URL}\"}}' "
            f"--draft-ok 'stacked on o/r#4' --draft-kind keep_draft")))
    assert rc == 0, out.getvalue()
    with kb.connect() as conn:
        assert _row(conn, tid)["status"] == "done"
    assert log == []


# --- the real writer seam (pr_hold_set) against a stand-in pr_hold.py under the board root -------------------------
# Mirrors hermes-home scripts/lib/pr_hold.py's contract: _root() (the readers' ledger root), held() (newest row wins,
# "operator hold (<by> at <at>): <why>"), write("set", ...). READER and WRITE roots are pinned per test.
_FAKE_PR_HOLD = """
import json, os
LEDGER = os.path.join("state", "pr-hold.jsonl")
READER, WRITE = @READER@, @WRITE@
def _root(root=None):
    return root or READER
def held(repo, pr, root=None):
    path = os.path.join(_root(root), LEDGER)
    why = None
    if not os.path.exists(path):
        return None
    for line in open(path, encoding="utf-8"):
        r = json.loads(line)
        if (r["repo"].casefold(), r["pr"]) == (repo.casefold(), int(pr)):
            why = ("operator hold (%s at %s): %s" % (r["by"], r["at"], r["why"] or "-")
                   if r["action"] == "set" else None)
    return why
def write(action, repo, pr, why, by, root=None, **_):
    path = os.path.join(root or WRITE, LEDGER)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps({"at": "2026-11-21T00:00:00Z", "repo": repo, "pr": int(pr), "action": action,
                            "by": by, "why": why}) + "\\n")
    if os.environ.get("FAKE_PR_HOLD_LABEL_FAIL"):   # the real write(): row appended first, then the label
        raise RuntimeError("label add rc=1 HTTP 403")
    return {}
"""


@pytest.fixture
def real_writer(board, monkeypatch):
    """complete_task -> mh.pr_hold_set (the production writer) with a stand-in pr_hold.py; ready is recorded."""
    root = kb.kanban_home()
    flips: list = []

    def install(reader, write):
        lib = root / "scripts" / "lib"
        lib.mkdir(parents=True, exist_ok=True)
        (lib / "pr_hold.py").write_text(_FAKE_PR_HOLD.replace("@READER@", repr(str(reader))).replace("@WRITE@", repr(str(write))))

    monkeypatch.setattr(mh, "_default_hold", lambda: mh.pr_hold_set)
    monkeypatch.setattr(fr, "_default_ready", lambda: (lambda repo, n: flips.append((repo, n)) or 0))
    return root, install, flips


def _ledger(root):
    path = Path(root) / "state" / "pr-hold.jsonl"
    return [json.loads(l) for l in path.read_text().splitlines()] if path.exists() else []


def test_real_writer_on_the_board_root_holds_reads_back_and_flips(real_writer):
    root, install, flips = real_writer
    install(root, root)
    with kb.connect() as conn:
        tid, run = _claimed(conn)
        assert _complete(conn, tid, run) is True
        assert tuple(_row(conn, tid)) == ("review", HOLDER)
    assert flips == [("o/r", 5)]
    assert [(r["repo"], r["pr"], r["action"], r["why"]) for r in _ledger(root)] == [("o/r", 5, "set", REASON)]


def test_pool_host_shape_reader_root_elsewhere_no_write_no_flip(real_writer, tmp_path):
    """The kernel's pr_hold resolves a ledger that is not the board's (a pool host's own root): refuse, no flip."""
    root, install, flips = real_writer
    pool = tmp_path / ("long-ci-tmp-" * 16) / "pool-host-root"   # CI tmp paths are long: the cause must survive
    install(pool, pool)
    with kb.connect() as conn:
        tid, run = _claimed(conn)
        assert _complete(conn, tid, run) is True
        assert tuple(_row(conn, tid)) == ("review", "human:apollo")
        res = _events(conn, tid, "completion_draft_override")[0]["merge_hold"]["o/r#5"]
    assert flips == [] and _ledger(pool) == [] and _ledger(root) == []
    assert res["ok"] is False and res["hold"].startswith(f"failed: {mh.CAUSE_READER_ROOT}")


def test_write_landing_in_a_non_reader_root_fails_read_back_no_flip(real_writer, tmp_path):
    """The write lands in a ledger the readers do not read: held() reads nothing back, so the PR stays draft."""
    root, install, flips = real_writer
    elsewhere = tmp_path / "local-ledger"
    install(root, elsewhere)
    with kb.connect() as conn:
        tid, run = _claimed(conn)
        assert _complete(conn, tid, run) is True
        assert tuple(_row(conn, tid)) == ("review", "human:apollo")
        res = _events(conn, tid, "completion_draft_override")[0]["merge_hold"]["o/r#5"]
    assert _ledger(elsewhere) and _ledger(root) == []
    assert flips == [] and res["ok"] is False and res["hold"].startswith(f"failed: {mh.CAUSE_READ_BACK}")


def test_ready_raising_is_recorded_not_raised(monkeypatch):
    def boom(repo, n):
        raise OSError("ace_gate.py missing")
    out = mh.apply(["o/r#5"], why="w", by="b", hold=lambda *a: None, ready=boom)
    assert out["o/r#5"]["hold"] == "set" and out["o/r#5"]["ok"] is False
    assert out["o/r#5"]["ready"].startswith("raised:")


def test_label_failure_after_the_row_records_held_label_missing_no_flip(real_writer, monkeypatch):
    """write() appends the ledger row, then the label add fails: the event says held (label missing), matching the
    ledger, and the PR is not flipped (Apollo note, 11-21 22:1x)."""
    root, install, flips = real_writer
    install(root, root)
    monkeypatch.setenv("FAKE_PR_HOLD_LABEL_FAIL", "1")
    with kb.connect() as conn:
        tid, run = _claimed(conn)
        assert _complete(conn, tid, run) is True
        assert tuple(_row(conn, tid)) == ("review", "human:apollo")
        res = _events(conn, tid, "completion_draft_override")[0]["merge_hold"]["o/r#5"]
    assert [r["action"] for r in _ledger(root)] == ["set"] and flips == []
    assert res["ok"] is False and res["hold"].startswith(mh.CAUSE_LABEL_MISSING) and "403" in res["hold"]
    assert "label add failed" in mh.note({"o/r#5": res})[0]


def test_write_failure_with_no_row_stays_failed(board, monkeypatch):
    """A write that raised and left no hold readable is a plain failure, never reported as held."""
    class Mod:
        @staticmethod
        def _root(root=None):
            return str(kb.kanban_home())
        @staticmethod
        def write(*a, **k):
            raise RuntimeError("ledger append failed")
        @staticmethod
        def held(*a, **k):
            return None
    monkeypatch.setattr(mh, "_load_pr_hold", lambda root: Mod)
    out = mh.apply(["o/r#5"], why="w", by="b", hold=mh.pr_hold_set, ready=lambda *a: 0)
    assert out["o/r#5"]["ok"] is False and out["o/r#5"]["hold"] == "failed: ledger append failed"


_REFUSAL = """
def refusal(repo, pr):
    return @REFUSAL@
"""


def test_a_hold_nobody_owes_a_read_is_refused_until_the_reason_names_its_end(real_writer, monkeypatch):
    """t_c5548498: 46 worker holds in a day kept PRs outside the kept classes waiting for an operator."""
    root, install, flips = real_writer
    writes: list = []

    def says(text):
        install(root, root)
        with open(root / "scripts" / "lib" / "pr_hold.py", "a", encoding="utf-8") as f:
            f.write(_REFUSAL.replace("@REFUSAL@", text))
    says("'%s#%d is not a kept class: it lands itself' % (repo, pr)")
    with kb.connect() as conn:
        tid, run = _claimed(conn)
        with monkeypatch.context() as m, pytest.raises(fr.DraftPrError, match="o/r#5 is not a kept class: it lands itself.*until: <event>"):
            # Prism 364cf841a102: refused before the gate writes the PR's Intent block
            m.setattr(fr, "_owns_draft", lambda *a: True)
            m.setattr(kanban_pr_intent, "applier_for_task", lambda *a: lambda repo, n: writes.append((repo, n)))
            _complete(conn, tid, run)
        assert _row(conn, tid)["status"] == "running" and _ledger(root) == [] and flips == [] and writes == []
        kb.complete_task(conn, tid, summary=f"done {PR_URL}", metadata={"pr_url": PR_URL}, expected_run_id=run,
                         draft_ok="lab job running; until: the lab is idle")
        assert _row(conn, tid)["status"] == "review"
    assert [r["why"] for r in _ledger(root)] == ["lab job running; until: the lab is idle"] and flips == [("o/r", 5)]


@pytest.mark.parametrize("text", ["None", "1 / 0", None])
def test_an_owed_or_unread_pr_or_an_old_pr_hold_is_held_as_before(real_writer, monkeypatch, text):
    root, install, flips = real_writer
    install(root, root)
    if text:
        with open(root / "scripts" / "lib" / "pr_hold.py", "a", encoding="utf-8") as f:
            f.write(_REFUSAL.replace("@REFUSAL@", text))
    with kb.connect() as conn:
        tid, run = _claimed(conn)
        assert _complete(conn, tid, run) is True
    assert [r["why"] for r in _ledger(root)] == [REASON] and flips == [("o/r", 5)]


# pr_hold.py as of t_757cb74c: `refusal` judges the end a hold names, `event_only` reads the one off switch.
_EVENT_REFUSAL = """
def event_only():
    return not os.path.exists(os.path.join(_root(), "state", "pr-hold-event-only.off"))
def refusal(repo, pr, gh=None, card=None, why="", until=""):
    asked = os.path.join(_root(), "asked.jsonl")
    with open(asked, "a", encoding="utf-8") as f:
        f.write(json.dumps([repo, pr, why, until]) + "\\n")
    return @REFUSAL@
"""
_LANDS = "None if until in ('o/r#6 is merged', 't_11111111 is done', '+6h') else 'o/r#5 lands itself'"


def _event_pr_hold(root, install, answer):
    install(root, root)
    with open(root / "scripts" / "lib" / "pr_hold.py", "a", encoding="utf-8") as f:
        f.write(_EVENT_REFUSAL.replace("@REFUSAL@", answer))


def _hand_back(reason):
    """-> the card's status after a merge-hold completion with ``reason``, or the refusal's text."""
    with kb.connect() as conn:
        tid, run = _claimed(conn)
        try:
            kb.complete_task(conn, tid, summary=f"done {PR_URL}", metadata={"pr_url": PR_URL}, expected_run_id=run,
                             draft_ok=reason)
        except mh.HoldNotOwed as exc:
            assert _row(conn, tid)["status"] == "running"
            return str(exc)
        return _row(conn, tid)["status"]


def test_until_text_is_judged_by_pr_hold_and_the_off_switch_restores_any_text(real_writer):
    """t_757cb74c: 42 worker holds in a day ended with `until: the operator has read it` and were never asked about."""
    root, install, flips = real_writer
    _event_pr_hold(root, install, _LANDS)
    read = "The card asks for a read. until: the operator has read PR 5"
    assert "o/r#5 lands itself" in _hand_back(read)
    assert _ledger(root) == [] and flips == []
    assert json.loads((root / "asked.jsonl").read_text()) == ["o/r", 5, read, "the operator has read PR 5"]
    (root / "state").mkdir(exist_ok=True)
    (root / "state" / "pr-hold-event-only.off").touch()
    assert _hand_back(read) == "review"
    assert [r["why"] for r in _ledger(root)] == [read] and flips == [("o/r", 5)]


@pytest.mark.parametrize("answer,until", [(_LANDS, "o/r#6 is merged"), (_LANDS, "t_11111111 is done"), (_LANDS, "+6h"),
                                          ("None", "the operator has read PR 5")])   # the last: a kept class
def test_an_until_pr_hold_accepts_is_held(real_writer, answer, until):
    root, install, flips = real_writer
    _event_pr_hold(root, install, answer)
    assert _hand_back(f"waits. until: {until}") == "review"
    assert len(_ledger(root)) == 1 and flips == [("o/r", 5)]


# hermes-home#23948: write() shortens an --until that mixes an operator's read with another PR's merge.
_SHORTENS = """
def open_sets(repo, pr, root=None):
    with open(os.path.join(_root(root), LEDGER), encoding="utf-8") as f:
        return [json.loads(line) for line in f]
_write = write
def write(action, repo, pr, why, by, until=None, **kw):
    try:
        return _write(action, repo, pr, why, by, **kw)
    finally:
        path = os.path.join(_root(), LEDGER)
        *rest, row = open_sets(repo, pr)
        row["until"] = until.split(" and the operator")[0]
        with open(path, "w", encoding="utf-8") as f:
            f.writelines(json.dumps(r) + "\\n" for r in [*rest, row])
"""


@pytest.mark.parametrize("label_fails", [False, True])
@pytest.mark.parametrize("until,dropped", [("o/r#6 is merged and the operator has read it", True), ("o/r#6 is merged", False)])
def test_the_handback_names_what_pr_hold_dropped_from_the_until(real_writer, monkeypatch, label_fails, until, dropped):
    root, install, _ = real_writer
    _event_pr_hold(root, install, "None")
    with open(root / "scripts" / "lib" / "pr_hold.py", "a", encoding="utf-8") as f:
        f.write(_SHORTENS)
    if label_fails:
        monkeypatch.setenv("FAKE_PR_HOLD_LABEL_FAIL", "1")
    with kb.connect() as conn:
        tid, run = _claimed(conn)
        kb.complete_task(conn, tid, summary=f"done {PR_URL}", metadata={"pr_url": PR_URL}, expected_run_id=run,
                         draft_ok=f"waits. until: {until}")
        summary = kb.latest_run(conn, tid).summary
    assert ("label add failed" in summary) is label_fails
    assert (f'it ends when "o/r#6 is merged"; the rest of your "until: {until}" was dropped' in summary) is dropped
    assert ("dropped" in summary) is dropped
