import json
import sqlite3
import tempfile
from datetime import datetime, timedelta, timezone, UTC
from pathlib import Path

import pytest

from agent.verification_evidence import (
    _effective_cwd,
    classify_verification_command,
    mark_workspace_edited,
    record_terminal_result,
    record_verify_run,
    verification_status,
)

@pytest.fixture(autouse=True)
def _ledger_on(monkeypatch):
    """The ledger is inert unless verify-on-stop is enabled; these tests exercise the ledger."""
    monkeypatch.setenv("HERMES_VERIFY_ON_STOP", "1")


def _node_project(root: Path) -> None:
    (root / "package.json").write_text(
        json.dumps({"scripts": {"test": "vitest", "lint": "eslint .", "dev": "vite"}})
    )
    (root / "pnpm-lock.yaml").write_text("")
    scripts = root / "scripts"
    scripts.mkdir()
    (scripts / "run_tests.sh").write_text("#!/bin/sh\n")


def _python_project(root: Path) -> None:
    (root / "pyproject.toml").write_text("[tool.pytest.ini_options]\n")


def test_lint_and_typecheck_are_not_reported_as_full_tests(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
    _node_project(tmp_path)

    lint = classify_verification_command(
        "pnpm run lint",
        cwd=tmp_path,
        session_id="s1",
        exit_code=0,
    )
    test = classify_verification_command(
        "pnpm run test -- tests/button.test.tsx",
        cwd=tmp_path,
        session_id="s1",
        exit_code=0,
    )

    assert lint is not None
    assert lint.kind == "lint"
    assert lint.scope == "full"
    assert test is not None
    assert test.kind == "test"
    assert test.scope == "targeted"


def test_shell_wrappers_match_but_echo_does_not(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
    _node_project(tmp_path)

    wrapped = classify_verification_command(
        "env CI=1 bash scripts/run_tests.sh tests/test_widget.py",
        cwd=tmp_path,
        session_id="s1",
        exit_code=0,
    )
    echoed = classify_verification_command(
        "echo scripts/run_tests.sh tests/test_widget.py",
        cwd=tmp_path,
        session_id="s1",
        exit_code=0,
    )

    assert wrapped is not None
    assert wrapped.canonical_command == "scripts/run_tests.sh"
    assert wrapped.scope == "targeted"
    assert echoed is None


@pytest.mark.parametrize("pipeline_status, expected", [([0, 0], "passed"), ([1, 0], "failed")])
def test_piped_verifier_uses_its_own_pipeline_status(tmp_path, monkeypatch, pipeline_status, expected):
    """``pytest | tail`` exits with tail's status; PIPESTATUS carries pytest's own."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
    _python_project(tmp_path)

    evidence = classify_verification_command(
        "pytest -q 2>&1 | tail -20", cwd=tmp_path, session_id="s1",
        exit_code=0, output="12 passed", pipeline_status=pipeline_status,
    )

    assert evidence is not None
    assert evidence.canonical_command == "pytest"
    assert evidence.status == expected


def test_piped_verifier_without_pipeline_status_is_not_evidence(tmp_path, monkeypatch):
    """Without PIPESTATUS the shell's code belongs to the filter, so nothing is proven."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
    _python_project(tmp_path)

    assert classify_verification_command(
        "pytest -q 2>&1 | tail -20", cwd=tmp_path, session_id="s1", exit_code=0,
    ) is None


@pytest.mark.parametrize("command, exit_code, pipeline_status, expected", [
    ("true | false && pytest -q | tail -5", 1, [0, 1], None),
    ("cd . && pytest -q | tail -5", 0, [1, 0], "failed"),
])
def test_piped_verifier_behind_and_counts_only_when_the_chain_ran(
    tmp_path, monkeypatch, command, exit_code, pipeline_status, expected,
):
    """A short-circuited ``&&`` skips the verifier and leaves an earlier pipeline's PIPESTATUS."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
    _python_project(tmp_path)

    evidence = classify_verification_command(
        command, cwd=tmp_path, session_id="s1", exit_code=exit_code, pipeline_status=pipeline_status,
    )

    assert (evidence and evidence.status) == expected


@pytest.mark.parametrize("pipeline_status", [[0], [1]])
def test_piped_verifier_with_single_pipeline_status_is_not_evidence(
    tmp_path, monkeypatch, pipeline_status,
):
    """A one-element PIPESTATUS belongs to a compound command (``!``, ``if``), not a pipe."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
    _python_project(tmp_path)

    assert classify_verification_command(
        "pytest -q 2>&1 | tail -20", cwd=tmp_path, session_id="s1",
        exit_code=0, pipeline_status=pipeline_status,
    ) is None


@pytest.mark.parametrize(
    "command",
    [
        "./venv/bin/python -m pytest tests/test_widget.py -q",
        "venv/bin/python3 -m pytest tests/test_widget.py -q",
        "/opt/venv/bin/python3.12 -m pytest tests/test_widget.py -q",
        ".venv/bin/python -I -B -m pytest -o pythonpath=.",
        "/usr/bin/python3.12 -u -m pytest tests/test_widget.py -q",
        "python -W ignore -X dev -m pytest tests/test_widget.py -q",
        "py -3.11 -m pytest tests/test_widget.py -q",
    ],
)
def test_venv_interpreter_path_matches_detected_pytest(tmp_path, monkeypatch, command):
    """A venv interpreter path is the same ``pytest`` run: the agent's usual spelling."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
    _python_project(tmp_path)

    evidence = classify_verification_command(
        command, cwd=tmp_path, session_id="s1", exit_code=0, output="12 passed",
    )

    assert evidence is not None
    assert evidence.canonical_command == "pytest"
    assert evidence.status == "passed"


@pytest.mark.parametrize(
    "command",
    [
        "python --version -m pytest",
        "python -c pass -m pytest",
        "python -h -m pytest",
    ],
)
def test_interpreter_flag_that_skips_the_module_is_not_evidence(tmp_path, monkeypatch, command):
    """A flag that exits before ``-m`` runs cannot produce passing evidence."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
    _python_project(tmp_path)

    assert classify_verification_command(
        command, cwd=tmp_path, session_id="s1", exit_code=0,
    ) is None


def test_dot_slash_script_invocation_matches_detected_script(tmp_path, monkeypatch):
    """``./scripts/run_tests.sh`` is the detected command run the obvious way."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
    _node_project(tmp_path)

    evidence = classify_verification_command(
        "./scripts/run_tests.sh", cwd=tmp_path, session_id="s1", exit_code=0,
    )

    assert evidence is not None
    assert evidence.canonical_command == "scripts/run_tests.sh"


@pytest.mark.parametrize("command", [
    "bash -s scripts/run_tests.sh", "sh -s scripts/run_tests.sh",
    "nice --help scripts/run_tests.sh", "timeout --help 300 scripts/run_tests.sh",
    "nohup --version scripts/run_tests.sh", "stdbuf --help scripts/run_tests.sh",
])
def test_flag_that_skips_the_script_is_not_evidence(tmp_path, monkeypatch, command):
    """``bash -s`` reads stdin and ``--help`` exits 0: the script named after it never runs."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
    _node_project(tmp_path)

    assert classify_verification_command(
        command, cwd=tmp_path, session_id="s1", exit_code=0,
    ) is None


@pytest.mark.parametrize(
    "command",
    ["timeout 300 pytest -q", "nice -n 5 pytest -q", "timeout 5m pytest -q", "timeout -s KILL 300 pytest -q",
     "timeout --signal=KILL -k 10 5m pytest -q", "stdbuf -oL nohup pytest -q"],
)
def test_status_preserving_wrapper_still_attributes_the_run(tmp_path, monkeypatch, command):
    """``timeout``/``nice`` return the child's status, so the run proves the verifier's."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
    _python_project(tmp_path)

    evidence = classify_verification_command(
        command, cwd=tmp_path, session_id="s1", exit_code=0,
    )

    assert evidence is not None
    assert evidence.canonical_command == "pytest"
    assert evidence.status == "passed"


@pytest.mark.parametrize(
    ("command_template", "cwd_source", "canonical"),
    [
        ("bash scripts/run_tests.sh tests/x.py", "repo", "scripts/run_tests.sh"),
        (
            "cd {repo} && bash scripts/run_tests.sh tests/x.py",
            "outside",
            "scripts/run_tests.sh",
        ),
        (
            "cd ~/repo && ./scripts/run_tests.sh tests/x.py",
            "outside",
            "scripts/run_tests.sh",
        ),
        (
            "env -u FOO bash scripts/run_tests.sh tests/x.py",
            "repo",
            "scripts/run_tests.sh",
        ),
        (
            "cd ~/repo && env -u FOO bash scripts/run_tests.sh tests/x.py",
            "outside",
            "scripts/run_tests.sh",
        ),
        (
            "cd {repo} && env -u FOO -u BAR ./scripts/run_tests.sh tests/x.py",
            "outside",
            "scripts/run_tests.sh",
        ),
        ("env TZ=UTC pytest tests/x.py", "repo", "pytest"),
        ("env -i TZ=UTC pytest tests/x.py", "repo", "pytest"),
        ("env HERMES_HOME=/tmp pytest tests/x.py", "repo", "pytest"),
    ],
)
def test_classifier_unwraps_cd_and_env_prefixes(
    tmp_path,
    monkeypatch,
    command_template,
    cwd_source,
    canonical,
):
    home = tmp_path / ".hermes"
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HOME", str(tmp_path))
    repo = tmp_path / "repo"
    repo.mkdir()
    _node_project(repo)
    _python_project(repo)

    evidence = classify_verification_command(
        command_template.format(repo=repo),
        cwd=repo if cwd_source == "repo" else home,
        session_id="s1",
        exit_code=0,
    )

    assert evidence is not None
    assert evidence.canonical_command == canonical
    assert evidence.kind == "test"
    assert evidence.scope == "targeted"
    assert Path(evidence.root) == repo.resolve()


@pytest.mark.parametrize("command", ["env", "env -i", "env -u FOO", "grep env foo"])
def test_classifier_does_not_treat_literal_env_as_a_prefix(
    tmp_path, monkeypatch, command
):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
    _python_project(tmp_path)

    assert classify_verification_command(command, cwd=tmp_path) is None


@pytest.mark.parametrize(
    "command",
    [
        "pytest || true",
        "pytest ; true",
        "pytest | tee test.log",
        "pytest &",
    ],
)
def test_masking_shell_control_is_not_verification_evidence(
    tmp_path, monkeypatch, command
):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
    _python_project(tmp_path)

    evidence = classify_verification_command(
        command,
        cwd=tmp_path,
        session_id="s1",
        exit_code=0,
    )

    assert evidence is None


@pytest.mark.parametrize("command", ["prepare && pytest", "pytest && report"])
def test_successful_and_chain_preserves_passing_evidence(
    tmp_path, monkeypatch, command
):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
    _python_project(tmp_path)

    evidence = classify_verification_command(
        command,
        cwd=tmp_path,
        session_id="s1",
        exit_code=0,
    )

    assert evidence is not None
    assert evidence.status == "passed"


@pytest.mark.parametrize("exit_code, expected", [(0, "passed"), (1, "failed")])
def test_final_verifier_after_sequence_owns_shell_exit_status(
    tmp_path, monkeypatch, exit_code, expected
):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
    _python_project(tmp_path)

    evidence = classify_verification_command(
        "prepare; pytest",
        cwd=tmp_path,
        session_id="s1",
        exit_code=exit_code,
    )

    assert evidence is not None
    assert evidence.status == expected


def test_quoted_shell_operator_remains_a_verifier_argument(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
    _python_project(tmp_path)

    evidence = classify_verification_command(
        "pytest -k 'passes || fails'",
        cwd=tmp_path,
        session_id="s1",
        exit_code=0,
    )

    assert evidence is not None
    assert evidence.status == "passed"


@pytest.mark.parametrize("redirect", ["2>&1", "&> test.log"])
def test_shell_redirection_does_not_hide_simple_verifier(tmp_path, monkeypatch, redirect):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
    _python_project(tmp_path)

    evidence = classify_verification_command(
        f"pytest {redirect}",
        cwd=tmp_path,
        session_id="s1",
        exit_code=0,
    )

    assert evidence is not None
    assert evidence.status == "passed"


def test_masked_ad_hoc_script_is_not_verification_evidence(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
    (tmp_path / "package.json").write_text("{}", encoding="utf-8")
    script = Path(tempfile.gettempdir()) / f"hermes-ad-hoc-{tmp_path.name}.py"
    script.write_text("raise SystemExit(1)\n", encoding="utf-8")
    try:
        evidence = classify_verification_command(
            f"python {script} || true",
            cwd=tmp_path,
            session_id="s1",
            exit_code=0,
        )
    finally:
        script.unlink(missing_ok=True)

    assert evidence is None


def test_masked_verifier_does_not_clear_edited_ledger_state(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
    _python_project(tmp_path)
    record_terminal_result(
        command="pytest",
        cwd=tmp_path,
        session_id="s1",
        exit_code=0,
        output="passed",
    )
    mark_workspace_edited(
        session_id="s1",
        cwd=tmp_path,
        paths=[str(tmp_path / "changed.py")],
    )

    result = record_terminal_result(
        command="pytest || true",
        cwd=tmp_path,
        session_id="s1",
        exit_code=0,
        output="1 failed",
    )

    assert result is None
    assert verification_status(session_id="s1", cwd=tmp_path)["status"] == "stale"


def test_temp_script_records_ad_hoc_evidence_without_canonical_suite(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
    (tmp_path / "package.json").write_text("{}", encoding="utf-8")
    script = Path(tempfile.gettempdir()) / f"hermes-ad-hoc-{tmp_path.name}.py"
    script.write_text("print('ok')\n", encoding="utf-8")
    try:
        evidence = classify_verification_command(
            f"python {script}",
            cwd=tmp_path,
            session_id="s1",
            exit_code=0,
            output="ok",
        )
    finally:
        script.unlink(missing_ok=True)

    assert evidence is not None
    assert evidence.canonical_command == "ad-hoc verification script"
    assert evidence.kind == "ad_hoc"
    assert evidence.scope == "targeted"
    assert evidence.status == "passed"


@pytest.mark.parametrize(
    "invocation",
    [
        "python3.12 {script}",
        "/usr/bin/python3 {script}",
        "/usr/bin/python3.12 {script}",
        "python3 -u {script}",
        "/usr/bin/env python3 {script}",
    ],
)
def test_versioned_or_absolute_interpreter_records_ad_hoc_evidence(tmp_path, monkeypatch, invocation):
    """A versioned, absolute or `env`-prefixed interpreter names the same interpreter as a bare
    `python3`. Matching only the bare token left the ad-hoc branch blind to the invocation shapes
    the verify-on-stop nudge itself hands the agent, so a passing run recorded no evidence and
    every later turn re-nudged the same workspace as unverified.
    """
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
    (tmp_path / "package.json").write_text("{}", encoding="utf-8")
    script = Path(tempfile.gettempdir()) / f"hermes-verify-{tmp_path.name}.py"
    script.write_text("print('ok')\n", encoding="utf-8")
    try:
        evidence = classify_verification_command(
            invocation.format(script=script),
            cwd=tmp_path,
            session_id="s1",
            exit_code=0,
            output="ok",
        )
    finally:
        script.unlink(missing_ok=True)

    assert evidence is not None
    assert evidence.kind == "ad_hoc"
    assert evidence.status == "passed"


def test_non_interpreter_command_touching_the_temp_script_is_not_evidence(tmp_path, monkeypatch):
    """The nudge also tells the agent to clean the temp script up. A command that merely names
    the script — `rm`, `chmod`, `cat` — runs no verification and must not satisfy the gate.
    """
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
    (tmp_path / "package.json").write_text("{}", encoding="utf-8")
    script = Path(tempfile.gettempdir()) / f"hermes-verify-{tmp_path.name}.py"

    for command in (f"rm -f {script}", f"/usr/bin/chmod +x {script}", f"/usr/bin/cat {script}"):
        evidence = classify_verification_command(command, cwd=tmp_path, session_id="s1", exit_code=0)
        assert evidence is None, f"{command!r} must not be recorded as verification evidence"


def test_file_tool_stales_evidence_by_session_id_for_absolute_edit(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
    _node_project(tmp_path)
    target = tmp_path / "src" / "app.ts"
    target.parent.mkdir()

    record_terminal_result(
        command="pnpm test",
        cwd=tmp_path,
        session_id="conversation",
        exit_code=0,
        output="green",
    )

    from tools.file_tools import write_file_tool

    result = json.loads(
        write_file_tool(
            str(target),
            "export const ok = true\n",
            task_id="turn",
            session_id="conversation",
        )
    )

    assert result["files_modified"] == [str(target.resolve())]
    assert verification_status(session_id="conversation", cwd=tmp_path)["status"] == "stale"
    assert verification_status(session_id="turn", cwd=tmp_path)["status"] == "unverified"


def test_workspace_verify_clears_stale_on_other_session(tmp_path, monkeypatch):
    """A hermes verify pass is a property of the workspace, not the session
    that ran the CLI (#103271)."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
    _python_project(tmp_path)
    changed = str(tmp_path / "changed.py")
    mark_workspace_edited(session_id="s-edit", cwd=tmp_path, paths=[changed])
    assert verification_status(session_id="s-edit", cwd=tmp_path)["status"] == "unverified"

    event = record_verify_run(root=tmp_path, session_id="default", ok=True, output="all green")
    assert event is not None
    status = verification_status(session_id="s-edit", cwd=tmp_path)
    assert status["status"] == "passed"
    assert status["evidence"]["canonical_command"] == "hermes verify"


def test_targeted_partial_verify_does_not_clear_other_session(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
    _python_project(tmp_path)
    record_verify_run(root=tmp_path, session_id="s-edit", ok=True)
    mark_workspace_edited(session_id="s-edit", cwd=tmp_path, paths=[str(tmp_path / "a.py")])
    assert verification_status(session_id="s-edit", cwd=tmp_path)["status"] == "stale"

    record_verify_run(root=tmp_path, session_id=None, ok=True, scope="targeted")

    status = verification_status(session_id="s-edit", cwd=tmp_path)
    assert status["status"] == "stale"


def test_failed_verify_does_not_erase_other_session_edit_record(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    monkeypatch.setenv("HERMES_HOME", str(home))
    _python_project(tmp_path)
    mark_workspace_edited(session_id="s-edit", cwd=tmp_path, paths=[str(tmp_path / "a.py")])

    record_verify_run(root=tmp_path, session_id=None, ok=False)

    row = sqlite3.connect(home / "verification_evidence.db").execute(
        "SELECT last_edit_at, changed_paths_json FROM verification_state WHERE session_id='s-edit'"
    ).fetchone()
    assert row is not None
    assert row[0] is not None
    assert verification_status(session_id="s-edit", cwd=tmp_path)["status"] != "passed"


def test_older_workspace_verify_does_not_clear_later_edit(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
    _python_project(tmp_path)
    record_verify_run(root=tmp_path, session_id="default", ok=True, output="old pass")
    mark_workspace_edited(
        session_id="s-edit",
        cwd=tmp_path,
        paths=[str(tmp_path / "changed.py")],
    )
    assert verification_status(session_id="s-edit", cwd=tmp_path)["status"] == "unverified"


def test_recording_expires_old_edit_only_state(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    monkeypatch.setenv("HERMES_HOME", str(home))
    _node_project(tmp_path)

    mark_workspace_edited(
        session_id="old-session",
        cwd=tmp_path,
        paths=[str(tmp_path / "src" / "app.ts")],
    )
    cutoff = (datetime.now(UTC) - timedelta(days=31)).isoformat()
    with sqlite3.connect(home / "verification_evidence.db") as conn:
        conn.execute("UPDATE verification_state SET last_edit_at = ?", (cutoff,))
        conn.commit()

    record_terminal_result(
        command="pnpm test",
        cwd=tmp_path,
        session_id="new-session",
        exit_code=0,
        output="new green",
    )

    status = verification_status(session_id="old-session", cwd=tmp_path)
    assert status["status"] == "unverified"
    assert status["changed_paths"] == []


# --- cd-prefix root resolution (verification-ledger false-positive fix) --------

def test_effective_cwd_honors_leading_cd(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    # `cd <repo> && pytest` from an unrelated tool cwd resolves to <repo>.
    assert _effective_cwd(f"cd {repo} && pytest -q", "/") == repo.resolve()


def test_effective_cwd_falls_back_when_no_cd(tmp_path):
    assert _effective_cwd("pytest -q", tmp_path) == tmp_path
    # relative cd resolves against the tool cwd
    (tmp_path / "sub").mkdir()
    assert _effective_cwd("cd sub && pytest", tmp_path) == (tmp_path / "sub").resolve()


def test_effective_cwd_ignores_cd_dash_flags_and_missing_dir(tmp_path):
    # `cd -`, flagged cd, and non-directories all fall back unchanged.
    assert _effective_cwd("cd - && pytest", tmp_path) == tmp_path
    assert _effective_cwd("cd -P /x && pytest", tmp_path) == tmp_path
    assert _effective_cwd(f"cd {tmp_path / 'nope'} && pytest", tmp_path) == tmp_path


def test_effective_cwd_relative_cd_with_no_base_falls_back(monkeypatch, tmp_path):
    # cwd=None + relative target must NOT resolve against the process CWD
    # (would otherwise credit an unrelated `tests/` dir that happens to exist).
    # Chdir into a dir that HAS a `tests/` subdir to make the bug observable.
    (tmp_path / "tests").mkdir()
    monkeypatch.chdir(tmp_path)
    assert _effective_cwd("cd tests && pytest", None) is None


def test_cd_prefixed_pytest_credits_the_repo_root_and_clears_stale(tmp_path, monkeypatch):
    """The false-positive fix, end to end.

    An edit marks the repo root stale; a `cd <repo> && pytest` run whose tool
    cwd is unrelated (here the HERMES_HOME dir) must still record a passing
    event against the repo root and flip status to passed — not drop it.
    """
    home = tmp_path / ".hermes"
    monkeypatch.setenv("HERMES_HOME", str(home))
    repo = tmp_path / "repo"
    repo.mkdir()
    _python_project(repo)

    mark_workspace_edited(
        session_id="s1",
        cwd=repo,
        paths=[str(repo / "mod.py")],
    )
    assert verification_status(session_id="s1", cwd=repo)["status"] == "unverified"

    # Tool cwd is HOME (unrelated), command cd's into the repo — the pre-fix bug.
    event = record_terminal_result(
        command=f"cd {repo} && python -m pytest tests/test_mod.py -q",
        cwd=home,
        session_id="s1",
        exit_code=0,
        output="1 passed",
    )
    assert event is not None
    assert Path(event["root"]) == repo.resolve()
    assert verification_status(session_id="s1", cwd=repo)["status"] == "passed"


@pytest.mark.parametrize(
    "interpreter",
    [r"C:\Users\me\venv\Scripts\python.exe", "python.EXE", "py -3"],
)
def test_windows_exe_interpreter_records_ad_hoc_evidence(tmp_path, monkeypatch, interpreter):
    """A venv's absolute ``Scripts\\python.exe`` (or the ``py`` launcher) is the interpreter shape
    Windows hands the agent; ``.exe`` must not hide it from the ad-hoc branch (review follow-up)."""
    from agent.verification_evidence import _find_ad_hoc_match

    monkeypatch.setattr(
        "agent.verification_evidence._is_temp_script_path",
        lambda token, root: "hermes-verify-" in token and token.endswith(".py"),
    )
    win_script = r"C:\Users\me\AppData\Local\Temp\hermes-verify-x.py"
    assert _find_ad_hoc_match(f"{interpreter} {win_script}", tmp_path) == []


def test_windows_backslash_ad_hoc_script_path_is_matched(tmp_path, monkeypatch):
    """Ad-hoc verification scripts with Windows backslash paths must be
    matched by ``_find_ad_hoc_match`` trying ``posix=False`` in addition to
    the default ``posix=True``. (#53553 / #65919)

    On Linux, ``Path`` doesn't parse Windows backslash paths, so we mock
    ``_is_temp_script_path`` to simulate the Windows environment where the
    path resolves correctly. The test verifies the posix=False splitting
    fallback — the actual fix from #53553.
    """
    from agent.verification_evidence import _find_ad_hoc_match

    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
    (tmp_path / "package.json").write_text("{}", encoding="utf-8")

    # On Windows, shlex.split(posix=True) eats backslashes as escape chars;
    # posix=False preserves them. Mock _is_temp_script_path so the test
    # focuses on the splitting fallback without needing a real Windows FS.
    def mock_is_temp_script(token, root):
        return "hermes-ad-hoc" in token and ".py" in token

    monkeypatch.setattr(
        "agent.verification_evidence._is_temp_script_path",
        mock_is_temp_script,
    )

    win_script = r"C:\Users\test\AppData\Local\Temp\hermes-ad-hoc-check.py"
    result = _find_ad_hoc_match(f"python {win_script}", tmp_path)
    assert result is not None, (
        "Windows backslash path should be matched via posix=False fallback"
    )
