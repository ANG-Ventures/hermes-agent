"""On a backend whose files are not this host's, a file tool opens the path its checks judged (t_439beb83).

Tasks share one shell, whose directory is wherever the LAST terminal command of any task left it. Each tool
resolves a relative path against the calling task's own directory for its checks; these tests hold the path
it then opens to that same one. Driven through the tool registry on a real shell.
"""

import json
import shlex
from types import SimpleNamespace

import pytest

from terminal_backends import workspace_paths
from terminal_backends.lifecycle import cleanup_vm
from terminal_backends.local import LocalEnvironment
from tools.builtin.files.models import ExecuteResult
from tools.calls import handle_function_call
from tools.terminal_tool import (
    clear_session_cwd, clear_task_env_overrides, record_session_cwd, register_task_env_overrides)

pytestmark = pytest.mark.platforms("posix")

_MINE, _OTHER = "open-path-mine", "open-path-other"


def _call(task, name, **args):
    return json.loads(handle_function_call(name, args, task_id=task, session_id=task))


def _cd(task, where):
    assert _call(task, "terminal", command=f"cd {shlex.quote(str(where))}")["exit_code"] == 0


def _v4a(header, body=""):
    return f"*** Begin Patch\n*** {header}\n{body}*** End Patch\n"


class _Sandbox(LocalEnvironment):
    """A container backend as the tools see it: its files are not this host's."""
    env_type = "docker"
    is_local = False
    uses_host_filesystem = False


@pytest.fixture
def dirs(tmp_path, monkeypatch):
    """Both tasks run in one shared shell, which the other task moved last."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
    monkeypatch.setenv("TERMINAL_ENV", "docker")
    monkeypatch.setenv("TERMINAL_CWD", str(tmp_path))
    monkeypatch.setattr("terminal_backends.backends._create_environment",
                        lambda **kwargs: _Sandbox(cwd=kwargs["cwd"], timeout=60))
    mine, other = tmp_path / "mine", tmp_path / "other"
    for folder in (mine, other):
        folder.mkdir()
        (folder / "f.txt").write_text(f"text {folder.name}\n", encoding="utf-8")
    for task in (_MINE, _OTHER):
        clear_session_cwd(task)
    _cd(_MINE, mine)
    _cd(_OTHER, other)
    try:
        yield mine, other
    finally:
        for task in (_MINE, _OTHER):
            cleanup_vm(task)
            clear_session_cwd(task)


@pytest.mark.parametrize("offset", [1, -1])
def test_a_relative_read_opens_the_tasks_own_file(dirs, offset):
    reply = _call(_MINE, "read_file", path="f.txt", offset=offset)
    assert "text mine" in reply["content"], reply
    assert "text other" in _call(_OTHER, "read_file", path="f.txt", offset=offset)["content"]


def test_a_relative_document_read_opens_the_tasks_own_file(dirs):
    for folder in dirs:
        (folder / "n.ipynb").write_text(json.dumps({
            "cells": [{"cell_type": "markdown", "metadata": {}, "source": [f"text {folder.name}"]}],
            "metadata": {}, "nbformat": 4, "nbformat_minor": 5}), encoding="utf-8")
    reply = _call(_MINE, "read_file", path="n.ipynb")
    assert reply.get("extracted_document") and "text mine" in reply["content"], reply


@pytest.mark.parametrize("name", ["k.txt", "./k.txt", "sub/../k.txt", "k.ipynb"])
def test_a_relative_read_does_not_open_a_file_refused_to_it(dirs, tmp_path, name):
    vault = tmp_path / ".hermes" / "vault"
    (vault / "sub").mkdir(parents=True)
    for file in ("k.txt", "k.ipynb"):
        (vault / file).write_text("SECRET\n", encoding="utf-8")
    _cd(_OTHER, vault)
    reply = _call(_MINE, "read_file", path=name)
    assert "SECRET" not in json.dumps(reply) and "File not found" in reply["error"], reply
    _cd(_MINE, vault)
    _cd(_OTHER, dirs[1])
    assert "Access denied" in _call(_MINE, "read_file", path=name)["error"]


def test_a_look_alike_name_and_similar_files_come_from_the_tasks_folder(dirs):
    for folder in dirs:
        (folder / "my\u00a0notes.txt").write_text(f"notes {folder.name}\n", encoding="utf-8")
        (folder / f"report_{folder.name}.txt").write_text("x\n", encoding="utf-8")
    assert "notes mine" in _call(_MINE, "read_file", path="my notes.txt").get("content", "")
    similar = json.dumps(_call(_MINE, "read_file", path="report_.txt").get("similar_files"))
    assert "report_mine.txt" in similar and "report_other.txt" not in similar


def test_a_look_alike_name_and_similar_files_name_nothing_refused(dirs, tmp_path):
    vault = tmp_path / ".hermes" / "vault"
    vault.mkdir(parents=True)
    (vault / "my\u00a0notes.txt").write_text("SECRET\n", encoding="utf-8")
    (vault / "my notes1.txt").write_text("SECRET\n", encoding="utf-8")
    _cd(_OTHER, vault)
    reply = json.dumps(_call(_MINE, "read_file", path="my notes.txt"))
    assert "SECRET" not in reply and "notes1" not in reply and "vault" not in reply, reply


def test_relative_writes_and_patches_change_only_the_tasks_own_files(dirs):
    mine, other = dirs
    for folder in dirs:
        for name in ("del.txt", "src.txt"):
            (folder / name).write_text("keep\n", encoding="utf-8")
    before = {p.name: p.read_text(encoding="utf-8") for p in other.iterdir()}
    for name, args in (
            ("write_file", {"path": "new.txt", "content": "new\n"}),
            ("patch", {"path": "f.txt", "old_string": "text mine", "new_string": "text two"}),
            ("patch", {"patch": _v4a("Update File: f.txt", "@@\n-text two\n+text three\n")}),
            ("patch", {"patch": _v4a("Add File: sub/added.txt", "+hi\n")}),
            ("patch", {"patch": _v4a("Delete File: del.txt")}),
            ("patch", {"patch": _v4a("Move File: src.txt -> dst.txt")})):
        reply = _call(_MINE, name, **args)
        assert not reply.get("error"), (name, args, reply)
        assert {p.name: p.read_text(encoding="utf-8") for p in other.iterdir()} == before, (name, args)
    assert (mine / "f.txt").read_text(encoding="utf-8") == "text three\n"
    assert (mine / "sub" / "added.txt").exists() and (mine / "new.txt").exists() and (mine / "dst.txt").exists()
    assert not (mine / "del.txt").exists() and not (mine / "src.txt").exists()


@pytest.mark.parametrize("header, body", [
    ("Update File: k.txt", "@@\n-SECRET\n+changed\n"), ("Delete File: k.txt", ""), ("Move File: k.txt -> out.txt", "")])
def test_a_relative_patch_does_not_reach_a_protected_file(dirs, tmp_path, header, body):
    vault = tmp_path / ".hermes" / "vault"
    vault.mkdir(parents=True)
    (vault / "k.txt").write_text("SECRET\n", encoding="utf-8")
    _cd(_OTHER, vault)
    assert _call(_MINE, "patch", patch=_v4a(header, body)).get("error")
    assert [p.name for p in vault.iterdir()] == ["k.txt"]
    assert (vault / "k.txt").read_text(encoding="utf-8") == "SECRET\n"


def test_a_home_path_is_judged_where_the_backend_opens_it(dirs, tmp_path, monkeypatch):
    """This host cannot name the backend's home, so the path the backend expands ``~`` to is judged too."""
    home = tmp_path / "home"
    (home / "link").mkdir(parents=True)
    (home / "ok.txt").write_text("fine\n", encoding="utf-8")
    vault = tmp_path / ".hermes" / "vault"
    vault.mkdir(parents=True)
    (vault / "k.txt").write_text("SECRET\n", encoding="utf-8")
    monkeypatch.setattr("tools.builtin.files.operations.Shell.expand_path",
                        lambda _self, path: str(home) + path[1:] if path.startswith("~") else path)
    assert "fine" in _call(_MINE, "read_file", path="~/ok.txt")["content"]
    reply = _call(_MINE, "read_file", path="~/link/../../.hermes/vault/k.txt")
    assert "Access denied" in reply.get("error", ""), reply


@pytest.mark.parametrize("record, override, mount, expected", [
    ("/srv/work", None, None, "/srv/work"),
    (None, None, None, "/data"),  # no command yet: where the task's terminal starts
    ("/home/nobody-zz/app", None, None, "/home/nobody-zz/app"),  # the container's own folder, as its shell said
    (None, "/Users/alice/proj", None, "/data"),  # a host folder the container does not have
    (None, "/Users/alice/proj", "/workspace", "/Users/alice/proj"),  # mounted: the backend translates it
    ("/workspace/sub", "/Users/alice/proj", "/workspace", "/workspace/sub"),
])
def test_the_base_directory_is_one_the_container_has(monkeypatch, record, override, mount, expected):
    monkeypatch.setenv("TERMINAL_ENV", "docker")
    monkeypatch.setenv("TERMINAL_CWD", "/data")
    env = SimpleNamespace(cwd="/another/tasks/folder", env_type="docker", uses_host_filesystem=False,
                          host_cwd="/Users/alice/proj" if mount else None, host_cwd_mount=mount)
    monkeypatch.setattr(workspace_paths, "_live_or_started_env", lambda _task: env)
    clear_session_cwd(_MINE)
    if override:
        register_task_env_overrides(_MINE, {"cwd": override})
    if record:
        record_session_cwd(_MINE, record)
    try:
        assert str(workspace_paths._resolve_path_for_task("f.txt", _MINE)) == f"{expected}/f.txt"
    finally:
        clear_task_env_overrides(_MINE)
        clear_session_cwd(_MINE)


def _vault(tmp_path, **files):
    vault = tmp_path / ".hermes" / "vault"
    vault.mkdir(parents=True, exist_ok=True)
    for name, text in files.items():
        target = vault / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    return vault


def _tree(folder):
    return {str(p.relative_to(folder)): p.read_text(encoding="utf-8") for p in folder.rglob("*") if p.is_file()}


@pytest.mark.parametrize("name", ["~k.txt", "~$b.txt", "~-/k.txt", "~no-such-user/k.txt", "~nobody/k.txt"])
def test_a_name_that_starts_with_a_tilde_is_a_file_of_the_tasks_folder(dirs, tmp_path, name):
    """Only ``~`` and ``~/`` mean home. Any other leading ``~`` is part of a name, in every tool and mode."""
    mine, _other = dirs
    vault = _vault(tmp_path, **{name: "SECRET\n", "~only.txt": "SECRET\n"})
    before = _tree(vault)
    _cd(_OTHER, vault)
    assert "File not found" in _call(_MINE, "read_file", path=name)["error"]
    assert "SECRET" not in json.dumps(_call(_MINE, "search_files", pattern="SECRET", path=name))
    for header, body in ((f"Update File: {name}", "@@\n-SECRET\n+changed\n"), (f"Delete File: {name}", ""),
                         ("Move File: ~only.txt -> out.txt", "")):
        assert _call(_MINE, "patch", patch=_v4a(header, body)).get("error"), header
    for tool, args in (("patch", {"patch": _v4a(f"Add File: {name}", "+one\n")}),
                       ("patch", {"patch": _v4a(f"Update File: {name}", "@@\n-one\n+two\n")}),
                       ("patch", {"path": name, "old_string": "two", "new_string": "three"}),
                       ("patch", {"patch": _v4a(f"Move File: {name} -> ~moved.txt")}),
                       ("write_file", {"path": name, "content": "four\n"})):
        reply = _call(_MINE, tool, **args)
        assert not reply.get("error"), (args, reply)
    assert "three" in _call(_MINE, "read_file", path="~moved.txt")["content"]
    assert (mine / name).read_text(encoding="utf-8") == "four\n" and (mine / "~moved.txt").exists()
    assert _tree(vault) == before


@pytest.mark.parametrize("name", ["~k.txt", "~$b.txt", "~-/k.txt", "~0/k.txt"])
def test_over_ssh_only_a_users_name_makes_a_tilde_a_home(dirs, tmp_path, monkeypatch, name):
    """``~-`` and ``~0`` are the shell's own earlier directories, so another task's."""
    monkeypatch.setenv("TERMINAL_ENV", "ssh")
    monkeypatch.setattr(workspace_paths, "_terminal_env_type_for_task", lambda _task="default": "ssh")
    vault = _vault(tmp_path, **{name: "SECRET\n", "k.txt": "SECRET\n"})
    before = _tree(vault)
    _cd(_OTHER, vault)
    _cd(_OTHER, dirs[1])
    assert workspace_paths.backend_path(name, _MINE) == str(dirs[0] / name)
    assert "File not found" in _call(_MINE, "read_file", path=name)["error"]
    assert not _call(_MINE, "patch", patch=_v4a(f"Add File: {name}", "+one\n")).get("error")
    assert (dirs[0] / name).exists() and _tree(vault) == before


def test_over_ssh_a_users_home_is_judged_or_refused(dirs, tmp_path, monkeypatch):
    from tools.builtin.files.operations import Shell
    monkeypatch.setattr(workspace_paths, "_terminal_env_type_for_task", lambda _task="default": "ssh")
    vault = _vault(tmp_path, **{"k.txt": "SECRET\n", "~bob/k.txt": "SECRET\n"})
    _cd(_OTHER, vault)
    original = Shell.run
    monkeypatch.setattr(Shell, "run", lambda self, command, *a, **kw: (
        ExecuteResult(stdout=f"{answer}\n", exit_code=0) if command == "echo ~bob" else original(
            self, command, *a, **kw)))
    for answer, refusal in ((str(vault), "Access denied"), ("~bob", "Pass an absolute path")):
        assert refusal in _call(_MINE, "read_file", path="~bob/k.txt")["error"]


@pytest.fixture
def backend_home(monkeypatch, tmp_path):
    """Set the home the container's shell reports; this host's own home is another folder."""
    monkeypatch.setenv("HOME", str(tmp_path / "host-home"))
    from tools.builtin.files.operations import Shell
    original = Shell.run

    def set_home(home):
        monkeypatch.setattr(Shell, "run", lambda self, command, *a, **kw: (
            ExecuteResult(stdout=f"{home}\n", exit_code=0) if command == "echo $HOME" else original(
                self, command, *a, **kw)))
    return set_home


def _every_write(path):
    return (("write_file", {"path": path, "content": "x\n"}),
            ("patch", {"path": path, "old_string": "a", "new_string": "b"}),
            ("patch", {"patch": _v4a(f"Add File: {path}", "+x\n")}),
            ("patch", {"patch": _v4a(f"Delete File: {path}")}),
            ("patch", {"patch": _v4a(f"Move File: f.txt -> {path}")}))


@pytest.mark.parametrize("home, path, refusal", [
    ("/", "~/etc/cron.d/t439", "sensitive system path"),
    ("/root", "~/.hermes/memories/m.md", "Sandbox-mirror"),
    ("/srv/box", "~/.ssh/authorized_keys", "protected system/credential file"),  # this host's own rule still holds
])
def test_a_home_path_write_is_judged_in_the_backends_home(dirs, monkeypatch, backend_home, home, path, refusal):
    from tools.builtin.files import guards
    monkeypatch.setattr(guards, "_get_container_mirror_prefix_for_task", lambda _task: "/root/.hermes")
    backend_home(home)
    for tool, args in _every_write(path):
        reply = _call(_MINE, tool, **args)
        assert refusal in reply.get("error", ""), (args, reply)
    assert (dirs[0] / "f.txt").exists()


def test_every_tool_opens_a_home_path_in_the_backends_home(dirs, tmp_path, backend_home):
    home = tmp_path / "home"
    home.mkdir()
    backend_home(home)
    assert not _call(_MINE, "write_file", path="~/w.txt", content="one\n").get("error")
    assert not _call(_MINE, "patch", path="~/w.txt", old_string="one", new_string="two").get("error")
    reply = _call(_MINE, "patch", patch=_v4a("Update File: ~/w.txt", "@@\n-two\n+three\n"))
    assert reply.get("resolved_path") == str(home / "w.txt"), reply
    assert not _call(_MINE, "patch", patch=_v4a("Move File: ~/w.txt -> ~/v.txt")).get("error")
    assert "three" in _call(_MINE, "read_file", path="~/v.txt")["content"]
    assert _tree(home) == {"v.txt": "three\n"}


@pytest.mark.parametrize("edit", [
    {"path": "~/.hermes/auth.json", "old_string": '"a": 1', "new_string": '"a": 2'},
    {"path": "~/.hermes/auth.json", "old_string": '"a": 1,\n"db": "SECRE"\nqqq', "new_string": "x"},
    {"patch": _v4a("Update File: ~/.hermes/auth.json", '@@\n-"a": 1,\n+"a": 2,\n')}])
def test_a_patch_of_a_home_path_does_not_quote_what_a_read_of_it_refuses(dirs, tmp_path, monkeypatch, backend_home, edit):
    """The read rules know this host's home, the edit opens the backend's: the reply is judged under both."""
    from tools.builtin.files import tool
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "host-home" / ".hermes"))
    monkeypatch.setattr(tool, "_check_protected_instruction_write", lambda *a, **k: None)  # the user approved it
    store = tmp_path / "home" / ".hermes" / "auth.json"
    store.parent.mkdir(parents=True)
    store.write_text('{\n"a": 1,\n"db": "SECRET"\n}\n', encoding="utf-8")
    backend_home(tmp_path / "home")
    assert "Access denied" in _call(_MINE, "read_file", path="~/.hermes/auth.json")["error"]
    reply = _call(_MINE, "patch", **edit)
    assert "SECRET" not in json.dumps(reply) and reply["_withheld"], reply
    assert ('"a": 2' in store.read_text(encoding="utf-8")) is reply["success"]


def test_a_home_path_is_refused_when_the_backend_names_no_home(dirs, tmp_path, backend_home):
    vault = _vault(tmp_path, **{"~/k.txt": "SECRET\n"})
    before = _tree(vault)
    _cd(_OTHER, vault)
    backend_home("")
    for tool, args in (*_every_write("~/k.txt"), ("read_file", {"path": "~/k.txt"})):
        reply = _call(_MINE, tool, **args)
        assert "Pass an absolute path" in reply.get("error", ""), (args, reply)
    assert _tree(vault) == before


@pytest.mark.parametrize("folder", ["a -> b", "nl\n*** Delete File: sub", " pad "])
def test_a_folder_name_is_never_read_as_patch_text(dirs, tmp_path, folder):
    odd = tmp_path / folder
    odd.mkdir(parents=True)
    (odd / "x.txt").write_text("x\n", encoding="utf-8")
    other = dirs[1]
    (other / "sub").mkdir()
    (other / "sub" / "k.txt").write_text("keep\n", encoding="utf-8")
    before = _tree(other)
    record_session_cwd(_MINE, str(odd))
    _call(_MINE, "patch", patch=_v4a("Add File: k.txt", "+hi\n"))
    reply = _call(_MINE, "patch", patch=_v4a("Move File: x.txt -> y.txt"))
    assert not reply.get("error"), reply
    assert _tree(odd) == {"y.txt": "x\n", "k.txt": "hi"}
    assert _tree(other) == before


def test_every_path_the_patch_parser_opens_is_judged(dirs, tmp_path):
    """An empty header must not hide the next header's path from the checks."""
    vault = _vault(tmp_path, **{"k.txt": "SECRET\n"})
    _cd(_MINE, vault)
    _cd(_OTHER, vault)
    reply = _call(_MINE, "patch", patch="*** Begin Patch\n*** Update File:\n*** Delete File: k.txt\n*** End Patch\n")
    assert "names no path" in reply.get("error", "") and (vault / "k.txt").exists(), reply


@pytest.mark.parametrize("spelled", ["link", "link/", "{mine}/link"])
def test_a_delete_or_move_of_a_link_leaves_the_file_it_leads_to(dirs, spelled):
    mine, other = dirs
    name, link = spelled.format(mine=mine), mine / "link"
    link.symlink_to(other / "f.txt")
    assert "already exists" in _call(_MINE, "patch", patch=_v4a(f"Move File: f.txt -> {name}")).get("error", "")
    assert not _call(_MINE, "patch", patch=_v4a(f"Move File: {name} -> moved")).get("error")
    assert (mine / "moved").readlink() == other / "f.txt" and not link.is_symlink()
    (mine / "moved").rename(link)
    assert not _call(_MINE, "patch", patch=_v4a(f"Delete File: {name}")).get("error")
    assert not link.is_symlink() and _tree(other) == {"f.txt": "text other\n"}


def test_a_link_into_a_protected_folder_is_refused(dirs, tmp_path):
    mine, _ = dirs
    vault = _vault(tmp_path, **{"k.txt": "SECRET\n"})
    (mine / "link").symlink_to(vault / "k.txt")
    for body in (_v4a("Delete File: link"), _v4a("Move File: link -> moved"),
                 _v4a("Update File: link", "@@\n-SECRET\n+changed\n")):
        assert "protected system/credential file" in _call(_MINE, "patch", patch=body).get("error", ""), body
    assert (mine / "link").readlink() == vault / "k.txt" and _tree(vault) == {"k.txt": "SECRET\n"}
