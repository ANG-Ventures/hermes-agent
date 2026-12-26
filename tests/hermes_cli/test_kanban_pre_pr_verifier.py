"""Forge L0 section 2.3 (a), card PRE t_7ff229a7: the pre-PR verifier runs in complete_task before the open-PR route.

The verifier itself (hermes-home scripts/lib/landable.py) is replaced by a stub script via KANBAN_PRE_PR_SCRIPT:
rc 1 + a JSON line with `text` = refused, anything else = landable / fail-open.
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_open_pr as op

PR = "o/r#7"


@pytest.fixture(autouse=True)
def _fixture_owners_are_fleet(monkeypatch):
    monkeypatch.setattr(op, "FLEET_OWNERS", op.FLEET_OWNERS | {"o"})


@pytest.fixture
def kanban_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    q = lambda repo, number: {"state": "OPEN"}  # noqa: E731
    monkeypatch.setattr(op, "_default_query", lambda: q)
    # the card's assignee is a real profile: the verifier runs with ITS env (Prism 3728a4da34a1)
    (home / "profiles" / "daedalus").mkdir(parents=True)
    (home / "profiles" / "daedalus" / ".env").write_text("GH_TOKEN=daedalus-token\n", encoding="utf-8")
    kb.init_db()
    return home


def _stub(tmp_path, monkeypatch, rc, text="pre-PR verifier refused o/r#7 @ x:\n  - draft: the PR is a draft -> ready it"):
    calls = tmp_path / "calls.jsonl"
    script = tmp_path / "landable_stub.py"
    script.write_text(
        "import json, sys\n"
        "open(%r, 'a').write(json.dumps(sys.argv[1:]) + '\\n')\n"
        "print(json.dumps({'landable': %r, 'text': %r}))\n"
        "sys.exit(%d)\n" % (str(calls), rc != 1, text, rc))
    monkeypatch.setenv("KANBAN_PRE_PR_SCRIPT", str(script))
    return calls


def _card(conn):
    tid = kb.create_task(conn, title="impl", assignee="daedalus")
    kb.claim_task(conn, tid)
    return tid


def _kinds(conn, tid):
    return [r["kind"] for r in conn.execute("SELECT kind FROM task_events WHERE task_id=? ORDER BY id", (tid,))]


def test_refused_pr_blocks_the_handoff_with_the_lander_text(kanban_home, tmp_path, monkeypatch):
    calls = _stub(tmp_path, monkeypatch, 1)
    with kb.connect() as conn:
        tid = _card(conn)
        with pytest.raises(kb.NotLandableError) as err:
            kb.complete_task(conn, tid, summary="shipped", survivor_pr=PR)
        assert "draft: the PR is a draft" in str(err.value) and "still in-flight" in str(err.value)
        assert err.value.prs == [PR]
        status = conn.execute("SELECT status FROM tasks WHERE id=?", (tid,)).fetchone()["status"]
        assert status == "running"
        assert "completion_blocked_pre_pr" in _kinds(conn, tid)
        assert "review_requested" not in _kinds(conn, tid)
    argv = json.loads(calls.read_text().splitlines()[0])
    assert argv == ["check", "--repo", "o/r", "--pr", "7", "--card", tid, "--worker", "daedalus", "--draft-ok"]


def test_drafts_stay_with_the_freshness_gate(kanban_home, tmp_path, monkeypatch):
    """Prism b1fdf6186eca: the verifier never pre-empts the freshness gate's draft handling (DraftPrError and the
    audited draft_ok override). The stub refuses unless it sees --draft-ok."""
    calls = tmp_path / "calls.jsonl"
    script = tmp_path / "landable_stub.py"
    script.write_text(
        "import json, sys\n"
        "open(%r, 'a').write(json.dumps(sys.argv[1:]) + '\\n')\n"
        "sys.exit(0 if '--draft-ok' in sys.argv else 1)\n" % str(calls))
    monkeypatch.setenv("KANBAN_PRE_PR_SCRIPT", str(script))
    monkeypatch.setattr("hermes_cli.kanban_pr_freshness.check", lambda *a, **k: {"prs": [], "draft_override": [PR]})
    monkeypatch.setattr("hermes_cli.kanban_survivor.preserve", lambda *a, **k: None)
    with kb.connect() as conn:
        tid = _card(conn)
        assert kb.complete_task(conn, tid, summary="ci vehicle", survivor_pr=PR, draft_ok="CI vehicle, left draft")
        assert "completion_blocked_pre_pr" not in _kinds(conn, tid)
    assert json.loads(calls.read_text().splitlines()[0])[-1] == "--draft-ok"


@pytest.mark.parametrize("rc", [0, 3])
def test_landable_or_unreadable_proceeds_to_the_open_pr_route(kanban_home, tmp_path, monkeypatch, rc):
    _stub(tmp_path, monkeypatch, rc)
    with kb.connect() as conn:
        tid = _card(conn)
        assert kb.complete_task(conn, tid, summary="shipped", survivor_pr=PR) is True
        assert conn.execute("SELECT status FROM tasks WHERE id=?", (tid,)).fetchone()["status"] == "review"
        assert "completion_blocked_pre_pr" not in _kinds(conn, tid)


def test_prose_mention_is_not_verified(kanban_home, tmp_path, monkeypatch):
    calls = _stub(tmp_path, monkeypatch, 1)
    with kb.connect() as conn:
        tid = _card(conn)
        assert kb.complete_task(conn, tid, summary="see https://github.com/o/r/pull/7 for context") is True
    assert not calls.exists()


def test_branch_owned_pr_is_verified(kanban_home, tmp_path, monkeypatch):
    """Operator send-back on b1fdf6186eca: a PR the card owns by head branch is verified even when the handoff
    metadata names nothing."""
    calls = _stub(tmp_path, monkeypatch, 1)
    with kb.connect() as conn:
        tid = _card(conn)
        q = lambda repo, number: {"state": "OPEN", "head_ref": f"daedalus/{tid}-fix"}  # noqa: E731
        monkeypatch.setattr(op, "_default_query", lambda: q)
        with pytest.raises(kb.NotLandableError) as err:
            kb.complete_task(conn, tid, summary="shipped in https://github.com/o/r/pull/7")
        assert err.value.prs == [PR]
        assert "completion_blocked_pre_pr" in _kinds(conn, tid)
        assert conn.execute("SELECT status FROM tasks WHERE id=?", (tid,)).fetchone()["status"] == "running"
    assert calls.exists()


def test_pre_pr_off_runs_nothing(kanban_home, tmp_path, monkeypatch):
    """No override + pre_pr missing/off in <root>/config/landing-policy.json: no subprocess at all."""
    monkeypatch.delenv("KANBAN_PRE_PR_SCRIPT", raising=False)
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    root = tmp_path / "vroot"
    (root / "config").mkdir(parents=True)
    (root / "scripts" / "lib").mkdir(parents=True)
    marker = tmp_path / "ran"
    (root / "scripts" / "lib" / "landable.py").write_text(
        "open(%r, 'w').write('x')\nimport json, sys\nprint(json.dumps({'landable': False}))\nsys.exit(1)\n" % str(marker))
    monkeypatch.setattr("hermes_constants.get_default_hermes_root", lambda **k: root)
    ref = op.extract_pr_refs(PR)
    for doc in (None, {"pre_pr": "off"}):
        if doc is not None:
            (root / "config" / "landing-policy.json").write_text(json.dumps(doc))
        assert kb._pre_pr_refusals(ref, task_id="t_x", worker="daedalus") == []
        assert not marker.exists()
    (root / "config" / "landing-policy.json").write_text(json.dumps({"pre_pr": "on"}))
    assert [pr for pr, _ in kb._pre_pr_refusals(ref, task_id="t_x", worker="daedalus")] == ["o/r#7"]
    assert marker.exists()
    assert sys.executable


def test_verifier_crash_fails_open(kanban_home, tmp_path, monkeypatch):
    """Prism 0b37fb2ab9a0: CPython exits 1 on an uncaught exception. rc 1 is a refusal ONLY when the last stdout
    line is the verdict JSON; a raising verifier is 'did not run' and the handoff proceeds."""
    script = tmp_path / "landable_raises.py"
    script.write_text("print('gathering')\nraise KeyError('boom')\n")
    monkeypatch.setenv("KANBAN_PRE_PR_SCRIPT", str(script))
    with kb.connect() as conn:
        tid = _card(conn)
        assert kb.complete_task(conn, tid, summary="shipped", survivor_pr=PR) is True
        assert conn.execute("SELECT status FROM tasks WHERE id=?", (tid,)).fetchone()["status"] == "review"
        assert "completion_blocked_pre_pr" not in _kinds(conn, tid)
    # a JSON last line that is NOT a refusal verdict (landable true / no key) is not a refusal either
    for line in ("{\"landable\": true}", "{\"pre_pr\": \"on\", \"error\": \"x\"}", "[1]"):
        script.write_text("import sys\nprint(%r)\nsys.exit(1)\n" % line)
        assert kb._pre_pr_refusals(op.extract_pr_refs(PR), task_id="t_x", worker="daedalus") == []


@pytest.mark.platforms("posix")
def test_verifier_runs_with_the_assignee_profile_env(kanban_home, tmp_path, monkeypatch):
    """Prism 3728a4da34a1: the subprocess gets the card's profile home + its own GH credentials, never the launch
    process's (a multiplexed gateway's os.environ is another profile's)."""
    monkeypatch.setenv("GH_TOKEN", "launch-token")
    dump = tmp_path / "env.json"
    script = tmp_path / "landable_env.py"
    script.write_text("import json, os, sys\njson.dump(dict(os.environ), open(%r, 'w'))\n"
                      "print(json.dumps({'landable': False, 'text': 'refused'}))\nsys.exit(1)\n" % str(dump))
    monkeypatch.setenv("KANBAN_PRE_PR_SCRIPT", str(script))
    got = kb._pre_pr_refusals(op.extract_pr_refs(PR), task_id="t_x", worker="daedalus")
    assert got == [(PR, "refused")]
    env = json.loads(dump.read_text())
    assert env["GH_TOKEN"] == "daedalus-token"
    assert os.path.realpath(env["HERMES_HOME"]) == os.path.realpath(kanban_home / "profiles" / "daedalus")
    # an assignee whose profile cannot be resolved: did not run (fail-open), never the ambient login
    dump.unlink()
    assert kb._pre_pr_refusals(op.extract_pr_refs(PR), task_id="t_x", worker="ghost") == []
    assert not dump.exists()


def _checks_by_pr(monkeypatch, took):
    """A limit of 1.8 s in place of 180, and a check process that needs ``took[pr]`` seconds."""
    import subprocess
    import threading

    from agent import shell_hook_spawner

    monkeypatch.setattr(kb, "_PRE_PR_BUDGET_S", 1.8)
    monkeypatch.setattr(shell_hook_spawner, "_REPLY_TIMEOUT_S", 0.05)
    seen, live, lock = {}, {"now": 0, "most": 0}, threading.Lock()

    def run(argv, timeout, env=None):
        pr = int(argv[argv.index("--pr") + 1])
        with lock:
            seen[pr] = timeout
            live["now"] += 1
            live["most"] = max(live["most"], live["now"])
        try:
            time.sleep(min(took[pr], timeout))
            if took[pr] > timeout:
                raise subprocess.TimeoutExpired(argv, timeout)
        finally:
            with lock:
                live["now"] -= 1
        return subprocess.CompletedProcess(argv, 0, json.dumps({"landable": True}), "")

    monkeypatch.setattr(shell_hook_spawner, "run", run)
    return seen, live


def _hand_back_prs(conn, tid, *numbers):
    return kb.complete_task(conn, tid, summary="shipped", metadata={
        "pr_url": [f"https://github.com/o/r/pull/{n}" for n in numbers]})


def test_three_slow_prs_each_get_the_whole_limit(kanban_home, tmp_path, monkeypatch):
    """t_48549e8a: three checks of 100 s each shared one 180 s limit in turn, so the handoff was refused (t_888f8c7e)."""
    _stub(tmp_path, monkeypatch, 0)
    seen, live = _checks_by_pr(monkeypatch, {7: 1.0, 8: 1.0, 9: 1.0})
    with kb.connect() as conn:
        tid = _card(conn)
        assert _hand_back_prs(conn, tid, 7, 8, 9) is True
        assert kb.get_task(conn, tid).status == "review"
        assert "completion_pre_pr_not_checked" not in _kinds(conn, tid)
    assert sorted(seen) == [7, 8, 9] and min(seen.values()) > 1.0
    assert live["most"] == 3


def test_a_handoff_never_runs_more_than_four_checks_at_once(tmp_path, monkeypatch):
    _stub(tmp_path, monkeypatch, 0)
    seen, live = _checks_by_pr(monkeypatch, dict.fromkeys(range(1, 12), 0.1))
    refs = op.extract_pr_refs(" ".join(f"o/r#{n}" for n in range(1, 12)))
    assert kb._pre_pr_refusals(refs, task_id="t_x", worker="") == []
    assert len(seen) == 11 and live["most"] == kb._PRE_PR_PARALLEL == 4


@pytest.mark.parametrize("numbers", [(7,), (7, 8, 9)])
def test_a_check_that_ran_out_of_time_hands_back_marked_not_checked(kanban_home, tmp_path, monkeypatch, numbers):
    """t_48549e8a: a refusal left finished, green PRs waiting for the operator (49 handoffs in 32 h)."""
    _stub(tmp_path, monkeypatch, 0)
    took = {7: 60.0, 8: 0.1, 9: 60.0}
    _checks_by_pr(monkeypatch, took)
    slow = [f"o/r#{n}" for n in numbers if took[n] > 1.8]
    with kb.connect() as conn:
        tid = _card(conn)
        assert _hand_back_prs(conn, tid, *numbers) is True
        assert kb.get_task(conn, tid).status == "review"
        assert "completion_blocked_pre_pr" not in _kinds(conn, tid)
        [row] = conn.execute("SELECT payload FROM task_events WHERE task_id=? AND "
                             "kind='completion_pre_pr_not_checked'", (tid,)).fetchall()
        assert json.loads(row["payload"])["prs"] == slow
        run = conn.execute("SELECT summary, metadata FROM task_runs WHERE task_id=? ORDER BY id DESC", (tid,)).fetchone()
        assert json.loads(run["metadata"])["pre_pr_not_checked"] == slow
        [line] = [ln for ln in run["summary"].splitlines() if "not checked" in ln]
        assert all(pr in line for pr in slow) and "o/r#8" not in line


def test_a_real_refusal_still_blocks_beside_an_unfinished_check(kanban_home, tmp_path, monkeypatch):
    import subprocess

    from agent import shell_hook_spawner

    def run(argv, timeout, env=None):
        if argv[argv.index("--pr") + 1] == "7":
            raise subprocess.TimeoutExpired(argv, timeout)
        return subprocess.CompletedProcess(argv, 1, json.dumps({"landable": False, "text": "no proof"}), "")

    _stub(tmp_path, monkeypatch, 0)
    monkeypatch.setattr(shell_hook_spawner, "run", run)
    with kb.connect() as conn:
        tid = _card(conn)
        with pytest.raises(kb.NotLandableError, match="no proof") as err:
            _hand_back_prs(conn, tid, 7, 8)
        assert err.value.prs == ["o/r#7", "o/r#8"] and "not checked: time limit" in str(err.value)
        assert kb.get_task(conn, tid).status == "running"


@pytest.mark.platforms("posix")
def test_a_killed_check_is_not_a_pass(tmp_path, monkeypatch):
    script = tmp_path / "killed.py"
    script.write_text("import os, signal\nos.kill(os.getpid(), signal.SIGKILL)\n")
    monkeypatch.setenv("KANBAN_PRE_PR_SCRIPT", str(script))
    [(pr, text)] = kb._pre_pr_refusals(op.extract_pr_refs(PR), task_id="t_x", worker="")
    assert pr == PR and "not checked: the check was killed (signal 9)" in text


def _hand_back(conn, tid):
    with pytest.raises(kb.NotLandableError) as err:
        kb.complete_task(conn, tid, summary="shipped", survivor_pr=PR)
    return str(err.value)


def test_a_second_not_checked_refusal_in_a_row_names_the_way_out(kanban_home, tmp_path, monkeypatch):
    """t_911c959a: "not checked" came with "fix the PR, then hand back" and no way out, so a card whose checks never
    run was handed back for ever."""
    import subprocess

    from agent import shell_hook_spawner

    refuses = {"rc": None}

    def run(argv, timeout, env=None):
        if refuses["rc"] is None:
            raise OSError("no spawner")
        return subprocess.CompletedProcess(argv, 1, json.dumps({"landable": False, "text": "no proof"}), "")

    _stub(tmp_path, monkeypatch, 0)
    monkeypatch.setattr(shell_hook_spawner, "run", run)
    with kb.connect() as conn:
        tid = _card(conn)
        first, second, third = (_hand_back(conn, tid) for _ in range(3))
        for text in (first, second, third):
            assert "not checked: the check could not start" in text and "not a PR fault" in text and "fix the PR" not in text
        assert "Hand back again to retry" in first and "kanban_block" not in first
        for text in (second, third):
            assert "kanban_block(" in text and "again to retry" not in text
        # A real refusal in between ends the row, and keeps its own instruction.
        refuses["rc"] = 1
        real = _hand_back(conn, tid)
        assert "fix the PR, then hand back" in real and "no proof" in real and "kanban_block" not in real
        refuses["rc"] = None
        assert "kanban_block" not in _hand_back(conn, tid)
        # So does a block the operator lifted.
        assert kb.block_task(conn, tid, reason="checks cannot start", kind="capability")
        assert kb.unblock_task(conn, tid)
        kb.claim_task(conn, tid)
        assert "kanban_block" not in _hand_back(conn, tid)


@pytest.mark.parametrize("goal_mode", [False, True])
def test_the_block_call_a_refusal_names_is_accepted_as_written(kanban_home, tmp_path, monkeypatch, goal_mode):
    """Prism 73328670ec8a: the text said to call kanban_block "with the cause", which kanban_block refuses. Prism
    9ad4da18b56d: the second such block goes to triage, and that ends the row like any other block."""
    import ast

    from agent import shell_hook_spawner
    from tools import kanban_tools as kt

    def run(argv, timeout, env=None):
        raise OSError('no "spawner"\nsocket')

    _stub(tmp_path, monkeypatch, 0)
    monkeypatch.setattr(shell_hook_spawner, "run", run)
    monkeypatch.setenv("HERMES_PROFILE", "daedalus")
    for var in ("HERMES_SESSION_ID", "HERMES_KANBAN_OWNER_PID"):  # set when a worker runs this file
        monkeypatch.delenv(var, raising=False)
    with kb.connect() as conn:
        tid = kb.create_task(conn, title="impl", assignee="daedalus", goal_mode=goal_mode)
        monkeypatch.setenv("HERMES_KANBAN_TASK", tid)
        for landed in ("blocked", "triage"):
            kb.claim_task(conn, tid)
            monkeypatch.setenv("HERMES_KANBAN_RUN_ID", str(kb.get_task(conn, tid).current_run_id))
            assert "kanban_block" not in _hand_back(conn, tid)
            [line] = [ln for ln in _hand_back(conn, tid).splitlines() if ln.startswith("kanban_block(")]
            args = {k.arg: ast.literal_eval(k.value) for k in ast.parse(line, mode="eval").body.keywords}
            out = json.loads(kt._handle_block(args))
            assert out.get("ok") is True, out
            assert kb.get_task(conn, tid).status == landed
            assert 'not checked: the check could not start (no "spawner" socket)' in args["reason"]
            assert f"\nunblock_when: ruling:{tid}-pre-pr-check" in args["reason"]
            if landed == "blocked":
                assert kb.unblock_task(conn, tid)
        # The operator resolves the triage card: the next refusal is a first one again.
        conn.execute("UPDATE tasks SET status = 'ready' WHERE id = ?", (tid,))
        conn.commit()
        kb.claim_task(conn, tid)
        assert "kanban_block" not in _hand_back(conn, tid)


def test_a_mixed_refusal_says_which_pr_to_fix():
    text = str(kb.NotLandableError("t_x", [("o/r#7", kb._NotChecked("o/r#7: not checked: time limit")),
                                           ("o/r#8", "o/r#8: no proof")], repeated=True))
    assert text.index("fix the PR") < text.index("o/r#8: no proof") < text.index("nothing to fix") < text.index("o/r#7")
    assert "kanban_block" not in text


@pytest.mark.platforms("posix")
@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root reads everything")
def test_an_unreadable_check_script_is_not_a_pass(tmp_path, monkeypatch):
    """Python exits 2 on a script it cannot open, which read as a pass."""
    from agent import shell_hook_spawner

    _stub(tmp_path, monkeypatch, 0)
    script = Path(os.environ["KANBAN_PRE_PR_SCRIPT"])
    script.chmod(0)
    monkeypatch.setattr(shell_hook_spawner, "run", lambda *a, **k: pytest.fail("launched"))
    got = kb._pre_pr_refusals(op.extract_pr_refs("o/r#7 o/r#8"), task_id="t_x", worker="")
    assert [pr for pr, _ in got] == ["o/r#7", "o/r#8"]
    assert all("not checked: the check script cannot be read" in text for _, text in got)


@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root searches every directory")
def test_a_check_script_in_a_closed_directory_is_not_an_absent_one(tmp_path, monkeypatch):
    """isfile() is False for both, so a directory the worker may not search passed every handoff (Prism 5b5294a983ed)."""
    from agent import shell_hook_spawner

    _stub(tmp_path, monkeypatch, 0)
    lib = tmp_path / "closed"
    lib.mkdir()
    script = Path(os.environ["KANBAN_PRE_PR_SCRIPT"]).rename(lib / "landable.py")
    monkeypatch.setenv("KANBAN_PRE_PR_SCRIPT", str(script))
    monkeypatch.setattr(shell_hook_spawner, "run", lambda *a, **k: pytest.fail("launched"))
    lib.chmod(0)
    try:
        got = kb._pre_pr_refusals(op.extract_pr_refs("o/r#7"), task_id="t_x", worker="")
    finally:
        lib.chmod(0o700)
    assert [pr for pr, _ in got] == ["o/r#7"]
    assert "not checked: the check script cannot be read" in got[0][1]


@pytest.mark.parametrize("absent", ["no-such-dir/landable.py", "a-file/landable.py"])
def test_an_absent_check_script_still_passes(tmp_path, monkeypatch, absent):
    from agent import shell_hook_spawner

    (tmp_path / "a-file").write_text("")
    monkeypatch.setenv("KANBAN_PRE_PR_SCRIPT", str(tmp_path / absent))
    monkeypatch.setattr(shell_hook_spawner, "run", lambda *a, **k: pytest.fail("launched"))
    assert kb._pre_pr_refusals(op.extract_pr_refs("o/r#7"), task_id="t_x", worker="") == []


@pytest.mark.parametrize("left, launched", [(4.9, False), (5.1, True)])
def test_no_check_is_started_with_less_time_than_a_launch_may_take(tmp_path, monkeypatch, left, launched):
    """A launch with 1 ms left gave up on a healthy spawner and dropped it (15 of 25 tries), so later hook servers
    started at low priority."""
    import subprocess
    from types import SimpleNamespace

    from agent import shell_hook_spawner

    _stub(tmp_path, monkeypatch, 0)
    monkeypatch.setattr(kb, "_PRE_PR_PARALLEL", 1)
    clock, ran = [1000.0], []

    def run(argv, timeout, env=None):
        ran.append(argv[argv.index("--pr") + 1])
        clock[0] += kb._PRE_PR_BUDGET_S - left
        return subprocess.CompletedProcess(argv, 0, json.dumps({"landable": True}), "")

    monkeypatch.setattr(kb, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(shell_hook_spawner, "run", run)
    got = kb._pre_pr_refusals(op.extract_pr_refs("o/r#7 o/r#8"), task_id="t_x", worker="")
    assert ran == (["7", "8"] if launched else ["7"])
    assert [pr for pr, text in got if "not checked: time limit" in text] == ([] if launched else ["o/r#8"])


def test_pr_lookup_is_pinned_to_github_com(monkeypatch):
    """Prism 7cf1422cf1d2: the assignee env may carry GH_HOST; every extracted ref is a github.com ref."""
    seen = {}

    def fake_run(argv, **kw):
        seen["argv"] = argv
        class R:  # noqa: D401
            returncode, stdout, stderr = 0, '{"state": "open", "head": {"ref": "x"}}', ""
        return R()

    monkeypatch.setattr(op.subprocess, "run", fake_run)
    op.query_pr_state("o/r", 7, env={"GH_HOST": "ghe.example.com", "GH_TOKEN": "t"})
    assert "--hostname" in seen["argv"] and seen["argv"][seen["argv"].index("--hostname") + 1] == "github.com"


@pytest.mark.platforms("posix")
def test_launch_profile_assignee_keeps_the_process_injected_token(kanban_home, monkeypatch):
    """Prism d637c235ac85: the assignee IS the launch profile and the only GitHub login is a token injected into
    the process (shell / service unit). The scrub dropped it and the verifier ran unauthenticated."""
    from hermes_cli import kanban_pr_acceptance as pa
    monkeypatch.setenv("GH_TOKEN", "injected-token")
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    home = pa._assignee_profile_home("default") or str(kanban_home)
    monkeypatch.setattr("terminal_backends.local._is_routed_home", lambda h: False)
    env = pa._gh_env(home)
    assert env is not None and env.get("GH_TOKEN") == "injected-token"


def test_candidate_query_keeps_an_indeterminate_ambient_read(kanban_home, tmp_path, monkeypatch):
    """Prism 3a5427313c61: the assignee's read says NOT_FOUND (its profile cannot see the private repo) and the
    ambient read is indeterminate (None: timeout / rate limit). Before, that collapsed to NOT_FOUND and the PR
    dropped out of still_open, so its verifier never ran. None must survive: open_pr_refs keeps an unreadable PR
    as a candidate (fail-closed, t_1bd02e0b) and the verifier runs on it."""
    seen = []

    def fake_query(repo, number, env=None):
        seen.append(env is not None)
        return {"state": op.NOT_FOUND} if env is not None else None

    monkeypatch.setattr(op, "query_pr_state", fake_query)
    monkeypatch.setattr(op, "_default_query", lambda: op.query_pr_state)
    monkeypatch.setattr(kb, "_assignee_gh_env", lambda who: (True, {"GH_TOKEN": "daedalus-token"}))
    monkeypatch.setattr("hermes_cli.kanban_survivor.preserve", lambda *a, **k: None)
    calls = _stub(tmp_path, monkeypatch, 1)                 # the verifier refuses whatever it is handed
    with kb.connect() as conn:
        tid = _card(conn)
        with pytest.raises(kb.NotLandableError) as err:
            kb.complete_task(conn, tid, summary="shipped", survivor_pr=PR)
        assert err.value.prs == [PR]                         # the PR stayed a candidate and was verified
        assert "completion_blocked_pre_pr" in _kinds(conn, tid)
    assert seen[:2] == [True, False], seen                   # assignee first, then the ambient fallback
    assert calls.exists()


def test_candidate_query_keeps_a_definite_ambient_404_when_the_assignee_read_fails(kanban_home, tmp_path,
                                                                                  monkeypatch):
    """Prism 3a5427313c61 (df6d7581): the assignee has no login of its own, so its read is None (gh 'not logged
    in'), and the ambient read is a definite 404. That is base behaviour (the ref names no PR): the card completes.
    Before, the None from the assignee read made the ref indeterminate and completion failed closed on every retry."""
    seen = []

    def fake_query(repo, number, env=None):
        seen.append(env is not None)
        return None if env is not None else {"state": op.NOT_FOUND}

    monkeypatch.setattr(op, "query_pr_state", fake_query)
    monkeypatch.setattr(op, "_default_query", lambda: op.query_pr_state)
    monkeypatch.setattr(kb, "_assignee_gh_env", lambda who: (True, {"GH_CONFIG_DIR": str(tmp_path / "empty")}))
    monkeypatch.setattr("hermes_cli.kanban_survivor.preserve", lambda *a, **k: None)
    calls = _stub(tmp_path, monkeypatch, 1)
    with kb.connect() as conn:
        tid = _card(conn)
        assert kb.complete_task(conn, tid, summary="shipped", survivor_pr="o/r#999") is True
        assert "completion_blocked_pre_pr" not in _kinds(conn, tid)
    assert seen[:2] == [True, False], seen
    assert not calls.exists()


def test_a_candidate_read_that_timed_out_is_not_read_again(kanban_home, monkeypatch):
    """t_ec935137: GitHub did not answer the assignee's read in time. The ambient read asks the same slow GitHub, so the
    PR counts as unreadable at once (fail-closed -> review) after ONE lookup."""
    asked = []

    def slow_gh(argv, **kw):
        asked.append(kw["timeout"])
        clock[0] += kw["timeout"]
        raise op.subprocess.TimeoutExpired(argv, kw["timeout"])

    clock = [1000.0]
    monkeypatch.setattr(op.time, "monotonic", lambda: clock[0])
    query = op.assignee_first(op.query_pr_state, lambda: (True, {"GH_TOKEN": "t"}))
    monkeypatch.setattr(op.subprocess, "run", slow_gh)
    assert query("o/r", 7) is None
    assert asked == [op.STATE_TIMEOUT_SECONDS] and op.STATE_TIMEOUT_SECONDS <= 5


@pytest.mark.parametrize("sees_it, branch, status", [
    ("daedalus-token", "daedalus/{tid}-follow-up", "review"),     # RED before: done
    ("launch-token", "daedalus/{tid}-follow-up", "review"),
    ("daedalus-token", "daedalus/t_0ther000-fix", "done"),        # another card's PR stays a mention
])
def test_a_slow_read_of_an_undeclared_pr_is_settled_as_the_assignee(kanban_home, monkeypatch, sees_it, branch, status):
    """Prism 7b0a5caed65d: the handoff declares a merged PR and names an open one in prose. That read runs out of time,
    and the head-branch read that then decides whose PR it is used the ambient login, which cannot see the private repo."""
    from types import SimpleNamespace

    from hermes_cli import kanban_pr_freshness as fr
    clock, real_run = [1000.0], op.subprocess.run

    def gh(argv, timeout=None, env=None, **kw):
        if argv[0] != "gh":
            return real_run(argv, timeout=timeout, env=env, **kw)

        def answer(rc, out="", err=""):
            return op.subprocess.CompletedProcess(argv, rc, out, err)

        if argv[-1].endswith("/pulls/1"):
            return answer(0, json.dumps({"state": "closed", "merged_at": "x", "head": {"ref": "main-work"}}))
        if not argv[-1].endswith("/pulls/7"):
            return answer(1, err="gh: HTTP 500")
        if timeout == op.STATE_TIMEOUT_SECONDS:                    # GitHub needs 6 s for this one
            clock[0] += timeout
            raise op.subprocess.TimeoutExpired(argv, timeout)
        if (env or os.environ).get("GH_TOKEN") != sees_it:
            return answer(1, err="gh: Not Found (HTTP 404)")
        return answer(0, json.dumps({"state": "open", "head": {"ref": branch.format(tid=tid), "sha": "a" * 40}}))

    monkeypatch.setenv("GH_TOKEN", "launch-token")
    monkeypatch.setattr(op, "time", SimpleNamespace(monotonic=lambda: clock[0], time=op.time.time))
    monkeypatch.setattr(op.subprocess, "run", gh)
    monkeypatch.setattr(op, "_default_query", lambda: op.query_pr_state)
    monkeypatch.setattr(fr, "_default_gh", lambda: fr.gh_api)
    monkeypatch.setattr(fr, "LOOKUP_RETRY_DELAY_S", 0)
    monkeypatch.setattr(kb, "_assignee_gh_env", lambda who: (True, {"GH_TOKEN": "daedalus-token"}))
    monkeypatch.setattr("hermes_cli.kanban_survivor.preserve", lambda *a, **k: None)
    with kb.connect() as conn:
        tid = _card(conn)
        assert kb.complete_task(conn, tid, summary="shipped. Follow-up: o/r#7", metadata={"pr_url": "o/r#1"}) is True
        assert conn.execute("SELECT status FROM tasks WHERE id=?", (tid,)).fetchone()["status"] == status


@pytest.mark.platforms("posix")
@pytest.mark.parametrize("answers_for", ["daedalus-token", "launch-token"])
def test_candidate_query_runs_as_the_assignee(kanban_home, tmp_path, monkeypatch, answers_for):
    """Prism 2125185a24e1: the open-PR candidate set is read with the SAME assignee env the verifier gets. A fake gh
    404s under the launch identity (another profile's token in a multiplexed gateway) and answers under the
    assignee's; the verifier must still run and refuse (on base the candidate set was empty and it was skipped).
    The converse (only the launch login can read it: an assignee with no login of its own) falls back to the
    ambient read, so the candidate set is never smaller than before."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    gh = bindir / "gh"
    gh.write_text(
        "#!/bin/sh\n"
        "if [ \"$GH_TOKEN\" = %s ]; then\n"
        "  echo '{\"state\": \"open\", \"head\": {\"ref\": \"feature/x\"}}'; exit 0\n"
        "fi\n"
        "echo 'gh: Not Found (HTTP 404)' >&2; exit 1\n" % answers_for)
    gh.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ.get('PATH', '')}")
    monkeypatch.setenv("GH_TOKEN", "launch-token")
    monkeypatch.setattr(op, "_default_query", lambda: op.query_pr_state)
    if answers_for == "daedalus-token":
        assert op.query_pr_state("o/r", 7) == {"state": op.NOT_FOUND}  # the launch identity cannot see it
    monkeypatch.setattr("hermes_cli.kanban_survivor.preserve", lambda *a, **k: None)  # its own gh read: out of scope
    calls = _stub(tmp_path, monkeypatch, 1)
    with kb.connect() as conn:
        tid = _card(conn)
        with pytest.raises(kb.NotLandableError) as err:
            kb.complete_task(conn, tid, summary="shipped", survivor_pr=PR)
        assert err.value.prs == [PR]
        assert "completion_blocked_pre_pr" in _kinds(conn, tid)
        assert conn.execute("SELECT status FROM tasks WHERE id=?", (tid,)).fetchone()["status"] == "running"
    assert calls.exists()

