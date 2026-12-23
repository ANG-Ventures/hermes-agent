"""Fork canary: a card that is archived undone leaves its work on a git ref (canary round 2, item A3).

``kanban_survivor.remove_workspace_dir`` keeps a tree with git data and calls ``push_unpushed_survivor`` for a card that
is not done: unpublished work goes to ``kanban-survivor/<card>`` on the repository's remote.
``tests/hermes_cli/test_kanban_survivor_push_not_pushed.py`` covers the function through ``kb.archive_task``; none of
it runs the operator's command. This does, through the real parser, with a local bare repository as the remote.

RED: delete the ``push_unpushed_survivor(conn, task_id, workspace)`` call in ``remove_workspace_dir``.
"""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_workspace as kbw
from hermes_cli import kanban_survivor as ks
from tests.fork_canaries.test_fork_canary_kanban_survivors import _cli, home  # noqa: F401  (fixture)


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True,
                          stdin=subprocess.DEVNULL).stdout.strip()


def test_archive_command_pushes_unpublished_work_and_keeps_the_tree(home, tmp_path, monkeypatch, capsys):  # noqa: F811
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for who in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{who}_NAME", "canary")
        monkeypatch.setenv(f"GIT_{who}_EMAIL", "canary@example.invalid")
    monkeypatch.setattr(ks, "_temporary_roots", lambda: [tmp_path / "temporary"])
    remote = tmp_path / "remote.git"
    _git(tmp_path, "init", "-q", "--bare", str(remote))
    with kb.connect_closing() as conn:
        card = kb.create_task(conn, title="unfinished work")
        ws = kbw.resolve_workspace(kb.get_task(conn, card))
        kbw.set_workspace_path(conn, card, ws)
    _git(ws, "init", "-q", "-b", "main")
    (ws / "code.py").write_text("value = 1\n", encoding="utf-8")
    _git(ws, "add", ".")
    _git(ws, "commit", "-q", "-m", "base")
    _git(ws, "remote", "add", "origin", str(remote))
    _git(ws, "push", "-q", "origin", "HEAD:main")
    (ws / "code.py").write_text("value = 2  # the only copy\n", encoding="utf-8")

    assert _cli("archive", card) == 0, capsys.readouterr()
    assert (ws / "code.py").exists()
    refs = _git(remote, "for-each-ref", "--format=%(refname:short)").splitlines()
    assert f"kanban-survivor/{card}" in refs, f"the archived card's work is on no git ref: {refs}"
    assert _git(remote, "show", f"kanban-survivor/{card}:code.py") == "value = 2  # the only copy"
