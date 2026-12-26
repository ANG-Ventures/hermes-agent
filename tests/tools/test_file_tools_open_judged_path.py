"""On a backend whose files are not this host's, a file tool opens the path its checks judged (t_439beb83).

Tasks share one shell, whose directory is wherever the LAST terminal command of any task left it. Each tool
resolves a relative path against the calling task's own directory for its checks; these tests hold the path
it then opens to that same one. Driven through the tool registry on a real shell.
"""

import base64
import json
import re
import shlex
from types import SimpleNamespace

import pytest

from terminal_backends import workspace_paths
from terminal_backends.lifecycle import cleanup_vm
from terminal_backends.local import LocalEnvironment
from tools.builtin.files.models import ExecuteResult
from tools.calls import handle_function_call
from tools.terminal_tool import (
    _resolve_container_task_id, clear_session_cwd, clear_task_env_overrides, record_session_cwd, register_task_env_overrides)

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


@pytest.mark.parametrize("name", ["~link", "~link/", "./~link"])
def test_on_this_host_a_link_named_with_a_tilde_is_an_entry_too(tmp_path, monkeypatch, name):
    monkeypatch.setenv("TERMINAL_ENV", "local")
    monkeypatch.setenv("TERMINAL_CWD", str(tmp_path))
    target, link = tmp_path / "important.txt", tmp_path / "~link"
    target.write_text("keep\n", encoding="utf-8")
    link.symlink_to(target)
    try:
        assert not _call(_MINE, "patch", patch=_v4a(f"Move File: {name} -> moved")).get("error")
        assert (tmp_path / "moved").is_symlink() and target.exists()
        (tmp_path / "moved").rename(link)
        assert not _call(_MINE, "patch", patch=_v4a(f"Delete File: {name}")).get("error")
        assert not link.is_symlink() and target.read_text(encoding="utf-8") == "keep\n"
        link.symlink_to(tmp_path / "absent.txt")
        assert _call(_MINE, "patch", patch=_v4a(f"Move File: important.txt -> {name}")).get("error")
        assert target.exists() and not (tmp_path / "absent.txt").exists()
    finally:
        cleanup_vm(_MINE)
        clear_session_cwd(_MINE)


def test_a_write_to_a_link_that_leads_to_a_folder_leaves_nothing_in_it(dirs):
    mine, _ = dirs
    (mine / "folder").mkdir()
    (mine / "link").symlink_to(mine / "folder")
    for path in ("link", "folder"):
        assert "directory" in _call(_MINE, "write_file", path=path, content="x\n")["error"], path
        assert list((mine / "folder").iterdir()) == []


_NEEDLE = {"pattern": "needle"}


def test_a_search_of_several_paths_stays_in_the_tasks_folder_and_the_backends_home(dirs, tmp_path, backend_home):
    """Only what the model wrote is split. The folder and the home it resolves to can hold a blank or a comma."""
    mine, home = tmp_path / "My Docs, old", tmp_path / "a home"
    for folder in (mine, home, tmp_path / "My"):
        folder.mkdir()
    (mine / "m.txt").write_text("needle mine\n", encoding="utf-8")
    (home / "h.txt").write_text("needle home\n", encoding="utf-8")
    for strange in (tmp_path / "My" / "s.txt", dirs[1] / "k.txt", mine / "home"):
        strange.write_text("needle strange\n", encoding="utf-8")
    vault = _vault(tmp_path, **{"k.txt": "needle SECRET\n"})
    _cd(_MINE, mine)
    backend_home(home)
    for elsewhere in (dirs[1], vault):
        _cd(_OTHER, elsewhere)
        for path, found in (("~ k.txt", ["h.txt"]), ("~/no k.txt", []), ("~k.txt", []), ("~/no", []),
                            ("m.txt k.txt", ["m.txt"]), ("~/h.txt m.txt", ["h.txt", "m.txt"]),
                            ("~k.txt, m.txt", ["m.txt"])):
            reply = _call(_MINE, "search_files", path=path, **_NEEDLE)
            assert [m["path"].rpartition("/")[2] for m in reply.get("matches", [])] == found, (path, reply)
            assert "strange" not in json.dumps(reply) and "_omitted" not in reply, (path, reply)


def test_a_piece_of_a_search_path_that_a_read_refuses_is_not_searched(dirs, tmp_path):
    vault = _vault(tmp_path, **{"k.txt": "needle SECRET\n"})
    (dirs[0] / "m.txt").write_text("needle mine\n", encoding="utf-8")
    for piece in (vault, vault / "k.txt", vault / "absent.txt"):
        reply = _call(_MINE, "search_files", path=f"m.txt {piece}", **_NEEDLE)
        assert reply["total_count"] == 1 and "_omitted" not in reply, reply
        assert f"the read rules refuse: {piece}" in reply["warning"], reply


def test_a_search_takes_a_users_name_as_a_file_name(dirs, tmp_path, monkeypatch):
    """As ``read_file`` does: in a container ``~name/`` is no user's home."""
    from tools.builtin.files.operations import Shell
    original, home = Shell.run, tmp_path / "bob"
    home.mkdir()
    (home / "k.txt").write_text("needle bob\n", encoding="utf-8")
    monkeypatch.setattr(Shell, "run", lambda self, command, *a, **kw: (
        ExecuteResult(stdout=f"{home}\n", exit_code=0) if command == "echo ~bob" else original(self, command, *a, **kw)))
    for path in ("~bob/k.txt", "~bob/k.txt f.txt"):
        assert "needle bob" not in json.dumps(_call(_MINE, "search_files", path=path, **_NEEDLE)), path


def test_on_this_host_a_blank_in_the_home_does_not_split_a_search_path(tmp_path, monkeypatch):
    home = tmp_path / "a home"
    (home / "in").mkdir(parents=True)
    (home / "in" / "h.txt").write_text("needle home\n", encoding="utf-8")
    (tmp_path / "home").write_text("needle strange\n", encoding="utf-8")
    monkeypatch.setenv("TERMINAL_ENV", "local")
    monkeypatch.setenv("TERMINAL_CWD", str(tmp_path))
    monkeypatch.setattr("tools.builtin.files.operations.Shell.expand_path",
                        lambda _self, path: str(home) + path[1:] if path.startswith("~") else path)
    try:
        reply = json.dumps(_call(_MINE, "search_files", path="~/in ~/absent", **_NEEDLE))
        assert "needle home" in reply and "strange" not in reply, reply
    finally:
        cleanup_vm(_MINE)
        clear_session_cwd(_MINE)


class _Box(_Sandbox):
    """A container with files of its own: what is under ``seen`` there is not what this host has under that name."""
    seen = inside = ""

    def execute(self, command, cwd="", **kwargs):
        if program := re.search(r"b64decode\('([^']+)'\)", command):  # a delete runs an encoded program
            text = base64.b64decode(program[1]).decode().replace(self.seen, self.inside)
            command = command.replace(program[1], base64.b64encode(text.encode()).decode())
        reply = super().execute(command.replace(self.seen, self.inside), cwd.replace(self.seen, self.inside), **kwargs)
        self.cwd = self.cwd.replace(self.inside, self.seen)
        return {**reply, "output": reply["output"].replace(self.inside, self.seen)}


@pytest.fixture
def box(dirs, tmp_path, monkeypatch):
    """The container's own copy of ``tmp_path``. Its ``work`` folder, the task's, does not exist on this host."""
    inside = tmp_path / "container"
    (inside / "work").mkdir(parents=True)
    monkeypatch.setattr(_Box, "seen", str(tmp_path))
    monkeypatch.setattr(_Box, "inside", str(inside))
    monkeypatch.setattr("terminal_backends.backends._create_environment",
                        lambda **kwargs: _Box(cwd=str(tmp_path), timeout=60))
    cleanup_vm(_resolve_container_task_id(_MINE))  # the shell ``dirs`` brought up
    record_session_cwd(_MINE, str(tmp_path / "work"))
    yield inside
    cleanup_vm(_resolve_container_task_id(_MINE))


def _link_writes(path, old):
    return (("write_file", {"path": path, "content": "changed\n"}),
            ("patch", {"path": path, "old_string": old, "new_string": "changed"}),
            ("patch", {"patch": _v4a(f"Update File: {path}", f"@@\n-{old}\n+changed\n")}),
            ("patch", {"patch": _v4a(f"Delete File: {path}")}),
            ("patch", {"patch": _v4a(f"Move File: {path} -> moved")}),
            ("patch", {"patch": _v4a(f"Move File: f.txt -> {path}")}))


def test_a_link_only_the_container_has_is_judged_where_it_leads(box, tmp_path):
    vault = box / ".hermes" / "vault"
    vault.mkdir(parents=True)
    (vault / "k.txt").write_text("SECRET\n", encoding="utf-8")
    (box / "work" / "f.txt").write_text("fine\n", encoding="utf-8")
    (box / "work" / "link").symlink_to(vault / "k.txt")
    (box / "work" / "folder").symlink_to(vault)
    for path in ("link", "folder/k.txt", str(tmp_path / "work" / "link")):
        reply = _call(_MINE, "read_file", path=path)
        assert "Access denied" in reply.get("error", "") and "SECRET" not in json.dumps(reply), (path, reply)
        for tool, args in _link_writes(path, "SECRET"):
            reply = _call(_MINE, tool, **args)
            assert f"{tmp_path}/.hermes/vault/k.txt' is a protected" in reply.get("error", ""), (tool, args, reply)
    for path in ("folder/new.txt", "folder/new/sub.txt"):
        assert "is a protected" in _call(_MINE, "write_file", path=path, content="x\n").get("error", ""), path
    assert _tree(vault) == {"k.txt": "SECRET\n"} and (box / "work" / "link").is_symlink()


@pytest.mark.parametrize("reply", [{"output": "[Command timed out after 60s]", "returncode": 124},
                                   {"output": "cut off", "returncode": 0}], ids=["timeout", "cut-off"])
def test_nothing_is_opened_when_the_container_does_not_say_where_a_path_leads(box, monkeypatch, reply):
    vault = box / ".hermes" / "vault"
    vault.mkdir(parents=True)
    (vault / "k.txt").write_text("SECRET\n", encoding="utf-8")
    (box / "work" / "f.txt").write_text("fine\n", encoding="utf-8")
    (box / "work" / "link").symlink_to(vault / "k.txt")
    execute = _Box.execute
    monkeypatch.setattr(_Box, "execute", lambda self, command, cwd="", **kw: (
        dict(reply) if 'readlink -f "$p"' in command else execute(self, command, cwd, **kw)))
    for tool, args in (("read_file", {"path": "link"}), *_link_writes("link", "SECRET")):
        answer = _call(_MINE, tool, **args)
        assert "did not say where" in answer.get("error", "") and "SECRET" not in json.dumps(answer), (tool, args, answer)
    assert _tree(vault) == {"k.txt": "SECRET\n"} and (box / "work" / "link").is_symlink()


def test_following_links_leaves_the_shared_shell_where_it_was(dirs):
    from tools.builtin.files.tool import _get_file_ops
    env = _get_file_ops(_MINE).env
    assert env.cwd == str(dirs[1])
    for tool, args in (("read_file", {"path": str(dirs[0] / "f.txt")}), *_link_writes(str(dirs[0] / "f.txt"), "text mine")[:3]):
        _call(_MINE, tool, **args)
        assert env.cwd == str(dirs[1]), tool


def test_on_this_host_no_command_asks_where_links_lead(tmp_path, monkeypatch):
    """Resolving a path here follows its links already."""
    monkeypatch.setenv("TERMINAL_ENV", "local")
    monkeypatch.setenv("TERMINAL_CWD", str(tmp_path))
    asked = []
    monkeypatch.setattr("tools.builtin.files.tool.lead_to", lambda _shell, paths: asked.append(paths) or {})
    (tmp_path / "f.txt").write_text("one\n", encoding="utf-8")
    (tmp_path / "link").symlink_to(tmp_path / "f.txt")
    try:
        assert "one" in _call(_MINE, "read_file", path="link")["content"]
        for tool, args in _link_writes("link", "one"):
            _call(_MINE, tool, **args)
        assert asked == []
    finally:
        cleanup_vm(_MINE)
        clear_session_cwd(_MINE)


def test_a_link_in_the_container_that_leads_nowhere_special_still_works(box):
    (box / "work" / "real.txt").write_text("one\n", encoding="utf-8")
    (box / "work" / "link").symlink_to(box / "work" / "real.txt")
    assert "one" in _call(_MINE, "read_file", path="link")["content"]
    assert not _call(_MINE, "patch", path="link", old_string="one", new_string="two").get("error")
    assert (box / "work" / "link").is_symlink()
    assert (box / "work" / "real.txt").read_text(encoding="utf-8") == "two\n"
    assert not _call(_MINE, "patch", patch=_v4a("Delete File: link")).get("error")
    assert _tree(box / "work") == {"real.txt": "two\n"}


def test_a_patch_through_a_link_does_not_quote_what_a_read_refuses(box):
    (box / "work" / ".env").write_text("A=1\nKEY=SECRET\n", encoding="utf-8")
    (box / "work" / "link").symlink_to(box / "work" / ".env")
    assert "Access denied" in _call(_MINE, "read_file", path="link").get("error", "")
    reply = _call(_MINE, "patch", path="link", old_string="A=1", new_string="A=2")
    assert "SECRET" not in json.dumps(reply) and reply.get("_withheld"), reply


def test_a_link_to_an_instruction_file_asks_like_the_file(box):
    (box / "work" / "AGENTS.md").write_text("one\n", encoding="utf-8")
    (box / "work" / "link").symlink_to(box / "work" / "AGENTS.md")
    for tool, args in _link_writes("link", "one")[:3]:
        assert "protected agent-instruction file" in _call(_MINE, tool, **args).get("error", ""), args
    assert (box / "work" / "AGENTS.md").read_text(encoding="utf-8") == "one\n"
