"""``/kanban`` from a chat member (``host_paths=False``): no form that acts on the machine running Hermes."""

import argparse
import re

import pytest

from hermes_cli import kanban as kc
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_host_forms as khf

REFUSED = [
    "create t --body-file {path}", "create t --body-f {path}", "create t --body-file -",
    "create t --workspace dir:{path}", "create t --workspace ' dir:{path}'", "create t --workspace worktree:{path}",
    "attach {task} {path}", "comment {task} --body-file {path}", "edit {task} --body-file {path}",
    "complete {task} --json @{path}", "request-changes {task} why --coverage @{path}",
    "complete {task} --summary s --survivor-ref https://example.invalid/r.git#0123456789abcdef",
    "boards export side -o {path}", "boards export side", "boards import {path}",
    "boards create new --default-workdir {path}", "boards new new --default-workdir {path}",
    "boards set-default-workdir default {path}", "boards rm side --delete", "boards remove side --del",
    "boards delete side",
    "daemon --force --pidfile {path}", "dispatch", "dispatch --dry-run", "dispatch --max 3", "admit {task} --host any --reason r",
    "reclaim {task}", "reassign {task} other --reclaim", "set-model {task} --model m --reclaim",
    "gc --log-retention-days 1", "reclaim-workspaces", "resource release",
    "resource add {task} --kind container --id victim --host local",
    "resource mark {task} --kind container --id victim --host local --state kept --reason r",
    "clone https://example.invalid/r.git {path}", "base-check {path}", "coordinator status",
    "comment-archive whole {path} --archive {path}", "allocation --gate {path}",
    "session-closeout s --out {path}", "session-closeout s --root {path}",
]
ALLOWED = [
    "create t --body typed", "create t --workspace scratch", "create t --workspace worktree", "boards create new",
    "boards set-default-workdir default", "boards rm side", "list", "show {task}", "comment {task} hello",
    "reassign {task} other", "complete {task} --json '{{\"summary\": \"done\"}}'", "log {task}", "resource list {task}",
]


@pytest.fixture
def board(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.chdir(tmp_path)
    kb.init_db()
    kb.create_board("side")
    with kbc.connect_closing(board="default") as conn:
        return kb.create_task(conn, title="existing")


@pytest.mark.parametrize("form", REFUSED)
def test_a_form_that_acts_on_the_host_is_refused_before_it_runs(board, tmp_path, monkeypatch, form):
    target = tmp_path / "host-file.txt"
    target.write_text("HOST-FILE-CONTENT", encoding="utf-8")
    monkeypatch.setattr(kc, "kanban_command", lambda args: pytest.fail(f"{args.kanban_action} ran"))

    out = kc.run_slash("--board default " + form.format(path=target, task=board), host_paths=False)

    assert "admin-only" in out and "HOST-FILE-CONTENT" not in out
    assert str(target) not in out


@pytest.mark.parametrize("form", ALLOWED)
def test_a_board_verb_still_runs(board, monkeypatch, form):
    ran = []
    monkeypatch.setattr(kc, "kanban_command", lambda args: ran.append(args.kanban_action) or 0)
    out = kc.run_slash("--board default " + form.format(task=board), host_paths=False)
    assert ran and "admin-only" not in out


@pytest.mark.parametrize("form", ["create t --body-file {path}", "dispatch", "boards delete side"])
def test_an_admin_and_a_chat_without_an_admin_list_keep_every_form(board, tmp_path, monkeypatch, form):
    ran = []
    monkeypatch.setattr(kc, "kanban_command", lambda args: ran.append(args.kanban_action) or 0)
    kc.run_slash("--board default " + form.format(path=tmp_path / "x", task=board))
    assert ran


# Options whose help reads like a path but which only name something on the board or a remote.
_NO_HOST_PATH = {"scope", "repo", "metadata", "payload"}


def _path_options(parser, trail=()):
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            for sub in {id(p): (name, p) for name, p in reversed(action.choices.items())}.values():
                yield from _path_options(sub[1], (*trail, sub[0]))
        elif re.search(r"\b(PATH|DIR|FILE)\b", str(action.metavar)) or re.search(
                r"path|workdir|_file$|^(out|output|archive|dest|root)$", action.dest):
            yield trail, action


def test_every_option_that_takes_a_host_path_is_known_to_the_gate():
    """A new verb or option with a path metavar lands here until ``kanban_host_forms`` refuses it."""
    missed = []
    for trail, action in _path_options(kc._slash_parser()[0]):
        if action.dest in _NO_HOST_PATH or not trail or action.nargs == 0:
            continue
        args = argparse.Namespace(kanban_action=trail[0], **{action.dest: "@/etc/hostname"})
        if len(trail) > 1:
            setattr(args, f"{trail[0]}_action", trail[1])
        if khf.host_form(args) is None:
            missed.append((" ".join(trail), action.dest))
    assert missed == []
