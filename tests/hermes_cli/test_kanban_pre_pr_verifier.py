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


def test_all_prs_of_a_handoff_share_one_limit(tmp_path, monkeypatch):
    """t_c8c14453: the limit was 180 s per PR, so three slow checks could take 540 s inside a 420 s tool call."""
    import subprocess
    from types import SimpleNamespace

    from agent import shell_hook_spawner

    _stub(tmp_path, monkeypatch, 1)
    clock, limits = [1000.0], []

    def run(argv, timeout, env=None):
        limits.append(timeout)
        took = 100.0 if len(limits) == 1 else 1000.0  # the first PR is refused after 100 s, the next one hangs
        clock[0] += min(took, timeout)
        if took > timeout:
            raise subprocess.TimeoutExpired(argv, timeout)
        return subprocess.CompletedProcess(argv, 1, json.dumps({"landable": False, "text": "refused"}), "")

    monkeypatch.setattr(kb, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(shell_hook_spawner, "run", run)
    refs = op.extract_pr_refs("o/r#7 o/r#8 o/r#9")
    got = kb._pre_pr_refusals(refs, task_id="t_x", worker="")
    assert clock[0] - 1000.0 <= 180
    assert limits == [180.0, 80.0]
    # The refusal already found still stands, and a PR whose check did not finish is never counted as passed.
    assert got[0] == ("o/r#7", "refused")
    assert [pr for pr, text in got[1:] if "not checked: time limit" in text] == ["o/r#8", "o/r#9"]


@pytest.mark.parametrize("first", ["passes", "hangs"])
def test_prs_left_when_the_limit_runs_out_block_the_handoff(kanban_home, tmp_path, monkeypatch, first):
    """Operator send-back on #1271: three PRs, the first uses the whole limit. The unchecked ones were logged and
    counted as passed, so the handback went through."""
    import subprocess
    from types import SimpleNamespace

    from agent import shell_hook_spawner

    _stub(tmp_path, monkeypatch, 0)
    clock = [time.monotonic()]

    def run(argv, timeout, env=None):
        clock[0] += timeout
        if first == "hangs":
            raise subprocess.TimeoutExpired(argv, timeout)
        return subprocess.CompletedProcess(argv, 0, json.dumps({"landable": True}), "")

    monkeypatch.setattr(kb, "time", SimpleNamespace(**{**vars(time), "monotonic": lambda: clock[0]}))
    monkeypatch.setattr(shell_hook_spawner, "run", run)
    unchecked = ["o/r#8", "o/r#9"] if first == "passes" else ["o/r#7", "o/r#8", "o/r#9"]
    with kb.connect() as conn:
        tid = _card(conn)
        with pytest.raises(kb.NotLandableError, match="not checked: time limit") as err:
            kb.complete_task(conn, tid, summary="shipped", metadata={"pr_url": [
                f"https://github.com/o/r/pull/{n}" for n in (7, 8, 9)]})
        assert err.value.prs == unchecked
        assert conn.execute("SELECT status FROM tasks WHERE id=?", (tid,)).fetchone()["status"] == "running"


@pytest.mark.platforms("posix")
def test_a_killed_check_is_not_a_pass(tmp_path, monkeypatch):
    script = tmp_path / "killed.py"
    script.write_text("import os, signal\nos.kill(os.getpid(), signal.SIGKILL)\n")
    monkeypatch.setenv("KANBAN_PRE_PR_SCRIPT", str(script))
    [(pr, text)] = kb._pre_pr_refusals(op.extract_pr_refs(PR), task_id="t_x", worker="")
    assert pr == PR and "not checked: the check was killed (signal 9)" in text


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
    monkeypatch.setattr("tools.environments.local._is_routed_home", lambda h: False)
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

