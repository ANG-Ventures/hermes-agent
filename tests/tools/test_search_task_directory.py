"""A relative ``search_files`` runs in the calling task's own directory (t_7a261c0d).

Tasks share one shell, whose directory is wherever the LAST terminal command of any task left it. The
terminal and a relative ``read_file`` use the task's own recorded directory; these tests hold the search
to the same one. Driven through the tool registry on a real shell.
"""

import json
import shlex
from types import SimpleNamespace

import pytest

from agent import terminal_env_registry
from agent.terminal_env_provider import TerminalEnvironmentProvider
from terminal_backends.lifecycle import cleanup_vm
from terminal_backends.local import LocalEnvironment
from tools.builtin.files.operations import Shell, ShellFileOperations
from tools.builtin.files.tool import _search_cwd
from tools.calls import handle_function_call
from tools.terminal_tool import _resolve_container_task_id, clear_session_cwd, record_session_cwd

pytestmark = pytest.mark.platforms("posix")

_MINE, _OTHER = "search-dir-mine", "search-dir-other"


def _call(task, name, **args):
    return json.loads(handle_function_call(name, args, task_id=task, session_id=task))


def _cd(task, where):
    assert _call(task, "terminal", command=f"cd {shlex.quote(str(where))}")["exit_code"] == 0


def _pwd(task):
    return _call(task, "terminal", command="pwd -P")["output"].strip()


class _Sandbox(LocalEnvironment):
    """A container backend as the tools see it: its files are not this host's."""
    env_type = "docker"
    is_local = False
    uses_host_filesystem = False


@pytest.fixture(params=["native", "shell", "sandbox"])
def lane(request, tmp_path, monkeypatch):
    """``mine`` and ``other`` each hold one file; both tasks run in one shared shell."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
    monkeypatch.setenv("TERMINAL_ENV", "docker" if request.param == "sandbox" else "local")
    monkeypatch.setenv("TERMINAL_CWD", str(tmp_path))
    monkeypatch.setenv("HERMES_NATIVE_FILE_READ", "0" if request.param == "shell" else "1")
    if request.param == "sandbox":
        monkeypatch.setattr("terminal_backends.backends._create_environment",
                            lambda **kwargs: _Sandbox(cwd=kwargs["cwd"], timeout=60))
    for name in ("mine", "other"):
        (tmp_path / name).mkdir()
        (tmp_path / name / f"{name}.txt").write_text(f"needle {name}\n", encoding="utf-8")
    for task in (_MINE, _OTHER):
        clear_session_cwd(task)
    try:
        yield request.param
    finally:
        for task in (_MINE, _OTHER):
            cleanup_vm(task)
            clear_session_cwd(task)


def _names_only(reply, name):
    text = json.dumps(reply)
    other = {"mine": "other", "other": "mine"}[name]
    assert f"{name}.txt" in text and f"{other}.txt" not in text, reply


def _searches(task):
    for args in ({}, {"output_mode": "files_only"}, {"output_mode": "count"}):
        yield _call(task, "search_files", pattern="needle", path=".", **args)
    yield _call(task, "search_files", pattern="*.txt", target="files", path=".")


def test_a_relative_search_stays_in_the_tasks_directory_after_another_tasks_command(lane, tmp_path):
    _cd(_MINE, tmp_path / "mine")
    _cd(_OTHER, tmp_path / "other")
    for reply in _searches(_MINE):
        _names_only(reply, "mine")
    _names_only(_call(_MINE, "search_files", pattern="needle", path="mine.txt"), "mine")
    # ripgrep matches an anchored glob from the directory it runs in, whatever the path is.
    _names_only(_call(_MINE, "search_files", pattern="needle", path=str(tmp_path), file_glob="/*.txt"), "mine")
    for reply in _searches(_OTHER):
        _names_only(reply, "other")
    # The search moved neither task.
    assert _pwd(_MINE) == str((tmp_path / "mine").resolve())
    assert _pwd(_OTHER) == str((tmp_path / "other").resolve())


def test_a_task_that_ran_no_command_searches_its_start_directory(lane, tmp_path):
    (tmp_path / "start.txt").write_text("needle start\n", encoding="utf-8")
    _cd(_OTHER, tmp_path / "other")
    reply = json.dumps(_call(_MINE, "search_files", pattern="needle", path="."))
    assert "start.txt" in reply and "mine.txt" in reply, reply


def test_a_miss_in_another_tasks_directory_is_not_remembered_for_this_one(lane, tmp_path):
    _cd(_MINE, tmp_path / "mine")
    _cd(_OTHER, tmp_path / "other")
    for _ in range(2):
        assert "Path not found" not in json.dumps(_call(_MINE, "search_files", pattern="needle", path="mine.txt"))


def test_a_refused_file_stays_refused_in_either_directory(lane, tmp_path):
    home = tmp_path / ".hermes"
    (home / "vault").mkdir(parents=True, exist_ok=True)
    (home / "vault" / "x.txt").write_text("needle SECRET\n", encoding="utf-8")
    (home / "fine.txt").write_text("needle fine\n", encoding="utf-8")
    for mine, other in ((home, tmp_path / "other"), (tmp_path / "mine", home)):
        _cd(_MINE, mine)
        _cd(_OTHER, other)
        for path in (".", "vault", "vault/x.txt"):
            for args in ({}, {"output_mode": "files_only"}, {"output_mode": "count"}):
                reply = json.dumps(_call(_MINE, "search_files", pattern="needle", path=path, **args))
                assert "SECRET" not in reply, (mine, path, reply)
                if path == ".":
                    assert "x.txt" not in reply and ("fine.txt" if mine == home else "mine.txt") in reply, reply
                else:
                    assert json.loads(reply).get("error"), (mine, path, reply)


@pytest.mark.parametrize("backend, record, mount, expected", [
    ("docker", "/srv/work", None, "/srv/work"),
    ("docker", None, None, "/data"),  # no command yet: where the task's terminal starts
    ("docker", "/Users/alice/proj", "/workspace", "/workspace"),  # the host folder, as the container sees it
    ("docker", "/Users/alice/proj/sub", "/workspace", "/workspace/sub"),
    ("docker", "/Users/alice/proj", None, "/data"),  # a host folder the container does not have
    ("ssh", "/srv/work", None, "/srv/work"),
])
def test_a_remote_search_directory_is_one_the_backend_has(monkeypatch, backend, record, mount, expected):
    monkeypatch.setenv("TERMINAL_ENV", backend)
    monkeypatch.setenv("TERMINAL_CWD", "/data")
    env = SimpleNamespace(cwd="/another/tasks/folder", env_type=backend, uses_host_filesystem=False,
                          host_cwd="/Users/alice/proj" if mount else None, host_cwd_mount=mount)
    task = "search-dir-remote"
    clear_session_cwd(task)
    if record:
        record_session_cwd(task, record)
    try:
        assert _search_cwd(ShellFileOperations(env), task) == expected
    finally:
        clear_session_cwd(task)


class _RemoteHome(_Sandbox):
    """A backend whose user has another home than this process: its shell says so to ``~`` and ``echo $HOME``.
    ``answer`` is what the shell gives for ``echo $HOME`` when that is not its home."""
    home, answer = "", None

    def __init__(self, *, cwd, timeout):
        super().__init__(cwd=self.home, timeout=timeout, env={"HOME": self.home})
        self.cwd = cwd

    def execute(self, command, cwd="", **kwargs):
        if command == "echo $HOME" and self.answer is not None:
            return {"output": self.answer, "returncode": 0}
        return super().execute(command, cwd, **kwargs)


class _Ssh(_RemoteHome):
    env_type = "ssh"


class _HomeSandbox(TerminalEnvironmentProvider):
    """A plugin container whose commands start in the sandbox's own home."""
    name = "homebox"
    is_remote = is_container = True
    default_cwd = "~"
    reports_home = True

    def is_available(self):
        return True

    def create_environment(self, *, cwd, timeout, **kwargs):
        env = _RemoteHome(cwd=cwd, timeout=timeout)
        env.env_type = self.name
        if self.reports_home:
            env.cwd = env.home
        return env


@pytest.fixture(params=["ssh", "ssh-home-known", "plugin", "plugin-home-unknown"])
def home_backend(request, tmp_path, monkeypatch):
    """A remote backend whose commands start in ``~``. This process has another HOME, but its Hermes home has the
    path the remote user's has; its TERMINAL_CWD names a folder the plugin sandbox does not have."""
    remote_home = (tmp_path / "remote-home").resolve()
    for name in ("remote-home", "other", "host-home"):
        (tmp_path / name).mkdir()
    (remote_home / "mine.txt").write_text("needle mine\n", encoding="utf-8")
    (tmp_path / "other" / "other.txt").write_text("needle other\n", encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(remote_home / ".hermes"))
    monkeypatch.setenv("HOME", str(tmp_path / "host-home"))
    monkeypatch.setattr(_RemoteHome, "home", str(remote_home))
    terminal_env_registry._reset_for_tests()
    if request.param.startswith("ssh"):
        def ssh(**kwargs):
            env = _Ssh(cwd=kwargs["cwd"], timeout=60)
            env._remote_home, env._remote_home_detected = str(remote_home), request.param == "ssh-home-known"
            return env
        monkeypatch.setenv("TERMINAL_ENV", "ssh")
        monkeypatch.setenv("TERMINAL_SSH_HOST", "box.lan")
        monkeypatch.setenv("TERMINAL_CWD", "~")
        monkeypatch.setattr("terminal_backends.backends._create_environment", ssh)
    else:
        provider = _HomeSandbox()
        provider.reports_home = request.param == "plugin"
        terminal_env_registry.register_provider(provider)
        monkeypatch.setenv("TERMINAL_ENV", provider.name)
        monkeypatch.setenv("TERMINAL_CWD", "/Users/alice/proj")
    for task in (_MINE, _OTHER):
        clear_session_cwd(task)
    try:
        yield request.param
    finally:
        for task in (_MINE, _OTHER):
            cleanup_vm(_resolve_container_task_id(task))
            clear_session_cwd(task)
        terminal_env_registry._reset_for_tests()


def test_a_task_that_ran_no_command_searches_the_remote_home(home_backend, tmp_path):
    _cd(_OTHER, tmp_path / "other")
    for reply in _searches(_MINE):
        _names_only(reply, "mine")
    assert _pwd(_MINE) == str((tmp_path / "remote-home").resolve())


@pytest.mark.parametrize("home_backend", ["ssh", "plugin-home-unknown"], indirect=True)
@pytest.mark.parametrize("rg", [True, False], ids=["rg", "grep"])
def test_a_search_in_the_remote_home_does_not_show_a_refused_file(home_backend, tmp_path, monkeypatch, rg):
    """``~`` is the remote home for the search and this process's for the read checks: unless both get one absolute
    path, the checks look for the refused files in the wrong home."""
    if not rg:
        real = Shell.resolve_command
        monkeypatch.setattr(Shell, "resolve_command", lambda self, cmd: None if cmd == "rg" else real(self, cmd))
    home = tmp_path / "remote-home" / ".hermes"
    (home / "vault").mkdir(parents=True, exist_ok=True)
    (home / "vault" / "v.txt").write_text("needle SECRET-V\n", encoding="utf-8")
    (home / "auth.json").write_text('{"k": "needle SECRET-A"}\n', encoding="utf-8")
    (home / "fine.txt").write_text("needle fine\n", encoding="utf-8")
    _cd(_OTHER, tmp_path / "other")
    for path in (".", ".hermes", ".hermes/vault/v.txt", ".hermes/auth.jso"):
        replies = [_call(_MINE, "search_files", pattern="needle", path=path, **args)
                   for args in ({}, {"output_mode": "files_only"}, {"output_mode": "count"}, {"limit": 1})]
        replies += [_call(_MINE, "search_files", pattern=name, target="files", path=path) for name in ("*.json", "*.txt")]
        for reply in replies:
            # The path the model asked for may be repeated to it.
            text = json.dumps(reply).replace(f"under {path}", "").replace(f"not found: {path}", "")
            assert "SECRET" not in text and "auth.json" not in text and "v.txt" not in text, (path, reply)
    assert "fine.txt" in json.dumps(_call(_MINE, "search_files", pattern="needle", path=".hermes"))


@pytest.mark.parametrize("home_backend", ["ssh", "plugin-home-unknown"], indirect=True)
@pytest.mark.parametrize("answer", ["", "TERM not set\n/home/me"], ids=["empty", "noise"])
def test_an_unknown_remote_home_is_not_searched(home_backend, tmp_path, monkeypatch, answer):
    monkeypatch.setattr(_RemoteHome, "answer", answer)
    for path in (".", "mine.txt", "~", f"{tmp_path} other"):
        error = _call(_MINE, "search_files", pattern="needle", path=path)["error"]
        assert "not known" in error and "cd to a directory with the terminal tool" in error, (path, error)
    # An absolute path does not need the home, and one cd makes the directory known.
    _names_only(_call(_MINE, "search_files", pattern="needle", path=str(tmp_path / "other")), "other")
    _cd(_MINE, tmp_path / "remote-home")
    _names_only(_call(_MINE, "search_files", pattern="needle", path="."), "mine")


@pytest.mark.parametrize("home_backend", ["ssh", "plugin-home-unknown"], indirect=True)
@pytest.mark.parametrize("answer", ["other", "gone"])
def test_a_home_answer_that_is_not_where_the_shell_starts_is_not_believed(home_backend, tmp_path, monkeypatch, answer):
    monkeypatch.setattr(_RemoteHome, "answer", str(tmp_path / answer))
    reply = _call(_MINE, "search_files", pattern="needle", path=".")
    assert "not known" in reply["error"], reply
    _names_only(_call(_MINE, "search_files", pattern="needle", path=str(tmp_path / "other")), "other")


@pytest.mark.parametrize("home_backend", ["ssh"], indirect=True)
def test_a_home_reached_through_a_link_is_believed(home_backend, tmp_path, monkeypatch):
    (tmp_path / "home-link").symlink_to(tmp_path / "remote-home")
    monkeypatch.setattr(_RemoteHome, "answer", str(tmp_path / "home-link"))
    _names_only(_call(_MINE, "search_files", pattern="needle", path="."), "mine")


@pytest.mark.parametrize("home_backend", ["ssh", "plugin-home-unknown"], indirect=True)
def test_an_absolute_path_with_a_blank_or_comma_needs_no_remote_home(home_backend, tmp_path, monkeypatch):
    """The path is one root when it exists. Only when it does not is it split, and each piece has to be placed."""
    monkeypatch.setattr(_RemoteHome, "answer", "")
    for name in ("a b", "c,d"):
        (tmp_path / name).mkdir()
        (tmp_path / name / "f.txt").write_text("needle spaced\n", encoding="utf-8")
    other = tmp_path / "other"
    for path in ("a b", "a b/f.txt", "c,d", "c,d/f.txt"):
        for args in ({"pattern": "needle"}, {"pattern": "*.txt", "target": "files"}):
            assert "f.txt" in json.dumps(_call(_MINE, "search_files", path=str(tmp_path / path), **args)), (path, args)
    both = json.dumps(_call(_MINE, "search_files", pattern="needle", path=f"{tmp_path / 'a b'}, {other}"))
    assert "f.txt" in both and "other.txt" in both, both
    # No piece exists: an ordinary miss, not a question about the home.
    missing = _call(_MINE, "search_files", pattern="needle", path=str(tmp_path / "no such/f.txt"))
    assert missing["error"].startswith("Path not found:"), missing
    # A piece that needs the directory, and a path that is relative because it starts with a blank.
    for path in (f"{other} mine.txt", f"{other}, ~", f" {other}"):
        reply = _call(_MINE, "search_files", pattern="needle", path=path)
        assert "not known" in reply["error"] and "other.txt" not in json.dumps(reply), (path, reply)


@pytest.mark.parametrize("home_backend", ["ssh"], indirect=True)
@pytest.mark.parametrize("rg", [True, False], ids=["rg", "grep"])
def test_a_hint_does_not_name_a_file_the_row_filter_drops(home_backend, tmp_path, monkeypatch, rg):
    """With the remote home undetected the row filter reads ``.hermes/auth.json`` as this process's. The zero-match and
    similar-path hints judged only the remote path."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "host-home" / ".hermes"))
    if not rg:
        real = Shell.resolve_command
        monkeypatch.setattr(Shell, "resolve_command", lambda self, cmd: None if cmd == "rg" else real(self, cmd))
    home = tmp_path / "remote-home" / ".hermes"
    (home / "vault").mkdir(parents=True)
    (home / "vault" / "v.txt").write_text("needle V\n", encoding="utf-8")
    (home / "auth.json").write_text('{"k": "needle A"}\n', encoding="utf-8")
    (home / "fine.txt").write_text("needle fine\n", encoding="utf-8")
    for path in (".", ".hermes", ".hermes/auth.jso", ".hermes/vaul"):
        for pattern in ("needle", "NEEDLE", "needle(", "need"):
            for args in ({}, {"limit": 1}, {"output_mode": "count"}, {"target": "files"}):
                reply = _call(_MINE, "search_files", pattern=pattern, path=path, **args)
                text = json.dumps(reply).replace(f"under {path}", "").replace(f"not found: {path}", "")
                assert not any(name in text for name in ("auth.json", "v.txt", "vault")), (path, pattern, args, reply)
    if rg:
        assert "fine.txt" in json.dumps(_call(_MINE, "search_files", pattern="NEEDLE", path=".hermes"))
    assert "fine.txt" in json.dumps(_call(_MINE, "search_files", pattern="needle", path=".hermes/fine.tx"))


@pytest.mark.parametrize("home_backend", ["plugin-home-unknown"], indirect=True)
def test_a_container_directory_below_its_home_is_never_this_hosts(home_backend, tmp_path, monkeypatch):
    """The terminal config replaces such a directory with the backend's default today; the search does not rely on it."""
    monkeypatch.setattr("tools.terminal_tool._resolve_config_cwd", lambda *_: ("~/work", None))
    (tmp_path / "remote-home" / "work").mkdir()
    (tmp_path / "remote-home" / "work" / "work.txt").write_text("needle work\n", encoding="utf-8")
    _cd(_OTHER, tmp_path / "other")
    for reply in _searches(_MINE):
        text = json.dumps(reply)
        assert "work.txt" in text and "mine.txt" not in text and "other.txt" not in text, reply


@pytest.mark.parametrize("home_backend", ["plugin"], indirect=True)
def test_the_home_a_sandbox_declared_is_searched_when_its_shell_names_none(home_backend, monkeypatch):
    monkeypatch.setattr(_RemoteHome, "answer", "")
    for reply in _searches(_MINE):
        _names_only(reply, "mine")


@pytest.mark.parametrize("native", ["1", "0"])
def test_a_missing_start_directory_is_an_error_that_says_how_to_clear_it(tmp_path, monkeypatch, native):
    (tmp_path / "parent.txt").write_text("needle parent\n", encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
    monkeypatch.setenv("TERMINAL_ENV", "local")
    monkeypatch.setenv("TERMINAL_CWD", str(tmp_path / "gone"))
    monkeypatch.setenv("HERMES_NATIVE_FILE_READ", native)
    clear_session_cwd(_MINE)
    try:
        error = _call(_MINE, "search_files", pattern="needle", path=".")["error"]
        assert "does not exist" in error and "cd to an existing directory with the terminal tool" in error
        _cd(_MINE, tmp_path)
        assert "parent.txt" in json.dumps(_call(_MINE, "search_files", pattern="needle", path="."))
    finally:
        cleanup_vm(_resolve_container_task_id(_MINE))
        clear_session_cwd(_MINE)
