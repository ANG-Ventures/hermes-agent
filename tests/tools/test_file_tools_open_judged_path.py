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
