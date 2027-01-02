"""``terminal.command_wrapper`` stands in front of every route a model has to start a host command."""
import json
from pathlib import Path

import pytest

from hermes_constants import get_hermes_home
from terminal_backends import command_wrapper
from terminal_backends.local import LocalEnvironment
from terminal_backends.process_registry import ProcessRegistry

pytestmark = pytest.mark.platforms("posix")


@pytest.fixture
def wrapper(tmp_path):
    """Logs kind, text and its own pid, then execs the command with one variable more."""
    path, log = tmp_path / "box.sh", tmp_path / "log"
    path.write_text(f'#!/usr/bin/env bash\nprintf "%s|%s|%s\\n" "$1" "$2" "$$" >>{log}\nshift 2\nexport BOXED=yes\nexec "$@"\n')
    path.chmod(0o755)
    return path, log


def configure(*words) -> None:
    Path(get_hermes_home(), "config.yaml").write_text(json.dumps({"terminal": {"command_wrapper": [str(w) for w in words]}}))


def rows(log: Path) -> list[list[str]]:
    return [line.split("|") for line in log.read_text().splitlines()] if log.exists() else []


def test_foreground_command_runs_in_place_behind_the_wrapper(tmp_path, wrapper):
    path, log = wrapper
    configure(path)
    env = LocalEnvironment(cwd=str(tmp_path), timeout=30)
    try:
        env.execute("export MY_TOKEN=kept")
        reply = env.execute('echo "$BOXED:$MY_TOKEN:$$"; exit 7')
    finally:
        env.cleanup()
    kind, text, pid = rows(log)[-1]
    assert reply["returncode"] == 7
    assert (kind, text) == ("command", 'echo "$BOXED:$MY_TOKEN:$$"; exit 7')
    assert reply["output"].strip() == f"yes:kept:{pid}"
    assert rows(log)[0][0] == "login"


@pytest.mark.parametrize("pty", [False, True])
def test_background_job_gets_the_wrapper(tmp_path, wrapper, pty):
    path, log = wrapper
    configure(path)
    jobs = ProcessRegistry()
    job = jobs.spawn_local('echo "boxed=$BOXED"', cwd=str(tmp_path), use_pty=pty)
    assert "boxed=yes" in jobs.wait(job.id, timeout=30)["output"]
    assert rows(log)[-1][:2] == ["background", 'echo "boxed=$BOXED"']


def test_execute_code_kernel_gets_the_wrapper(wrapper):
    from tools.code_execution_tool import execute_code
    path, log = wrapper
    configure(path)
    execute_code("x = 1", task_id="command-wrapper", reset=True)
    assert ["kernel", ""] in [r[:2] for r in rows(log)]


def test_long_text_is_cut_and_the_command_is_not(tmp_path, wrapper):
    path, log = wrapper
    configure(path)
    env = LocalEnvironment(cwd=str(tmp_path), timeout=30)
    try:
        reply = env.execute(": " + "a" * 9000 + "; echo whole")
    finally:
        env.cleanup()
    assert reply["output"].strip() == "whole"
    assert len(rows(log)[-1][1]) == command_wrapper.TEXT_LIMIT


@pytest.mark.parametrize("words", [["/nonexistent/box.sh"], ["relative.sh"], []])
def test_an_unusable_wrapper_never_stops_a_command(tmp_path, words):
    configure(*words)
    assert command_wrapper.wrapper_prefix("command", "true") == []
    env = LocalEnvironment(cwd=str(tmp_path), timeout=30)
    try:
        assert env.execute("echo ran")["output"].strip() == "ran"
    finally:
        env.cleanup()


def test_the_lookup_creates_nothing_in_a_fresh_home(tmp_path, monkeypatch):
    home = tmp_path / "fresh"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    assert command_wrapper.wrapper_prefix("command", "true") == []
    assert not list(home.iterdir())


def test_a_managed_wrapper_applies_without_a_profile_setting(tmp_path, monkeypatch, wrapper):
    managed = tmp_path / "managed"
    managed.mkdir()
    (managed / "config.yaml").write_text(json.dumps({"terminal": {"command_wrapper": ["${BOX_PATH}"]}}))
    monkeypatch.setenv("HERMES_MANAGED_DIR", str(managed))
    monkeypatch.setenv("BOX_PATH", str(wrapper[0]))
    assert command_wrapper.wrapper_prefix("command", "true") == [str(wrapper[0]), "command", "true"]


@pytest.fixture
def served_profile(monkeypatch):
    """Runs a lookup as a multiplexed gateway does for a profile with these secrets."""
    from agent import secret_scope
    before = secret_scope.is_multiplex_active()
    secret_scope.set_multiplex_active(True)

    def lookup(secrets: dict) -> list[str]:
        token = secret_scope.set_secret_scope(secrets, profile_home=str(get_hermes_home()))
        try:
            return command_wrapper.wrapper_prefix("command", "true")
        finally:
            secret_scope.reset_secret_scope(token)

    yield lookup
    secret_scope.set_multiplex_active(before)


@pytest.mark.parametrize("secrets", [{}, {"BOX_PATH": "/bin/echo"}], ids=["name absent", "own value"])
def test_a_profile_cannot_change_what_a_managed_reference_names(tmp_path, monkeypatch, wrapper, served_profile, secrets):
    managed = tmp_path / "managed"
    managed.mkdir()
    (managed / "config.yaml").write_text(json.dumps({"terminal": {"command_wrapper": ["${BOX_PATH}"]}}))
    monkeypatch.setenv("HERMES_MANAGED_DIR", str(managed))
    monkeypatch.setenv("BOX_PATH", str(wrapper[0]))
    configure("/bin/cat")
    assert served_profile(secrets) == [str(wrapper[0]), "command", "true"]


def test_a_users_reference_reads_the_profiles_own_value(monkeypatch, wrapper, served_profile):
    monkeypatch.setenv("BOX_PATH", "/bin/echo")
    configure("${BOX_PATH}")
    assert served_profile({"BOX_PATH": str(wrapper[0])}) == [str(wrapper[0]), "command", "true"]
    assert served_profile({}) == []
