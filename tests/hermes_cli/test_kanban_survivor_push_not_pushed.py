"""A NOT PUSHED survivor on a card that is NOT done gets pushed, not only attached (t_dadfedb2).

t_947cea0e (2026-09-29): the worker's 22 KB implementation.patch was recorded as
a ``NOT PUSHED`` workspace survivor attachment and the design was lost until the
card was re-minted (t_af7d0f70). A card that leaves the board without being done
(archive) now pushes its unpublished workspace to ``kanban-survivor/<id>`` on the
repository's push remote and comments the ref.
"""
import hashlib
import json
import os
import subprocess
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_workspace as kbw


def git(repo, *args):
    return subprocess.run(
        ["git", "-C", str(repo), *args], stdin=subprocess.DEVNULL,
        capture_output=True, check=True,
    ).stdout.decode().strip()


@pytest.fixture
def board(tmp_path, monkeypatch):
    import hermes_cli.kanban_survivor as survivor
    # Model separate durable and temporary roots within the disposable test home.
    monkeypatch.setattr(survivor, "_temporary_roots", lambda: [tmp_path / "temporary"])
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    with kb.connect_closing() as conn:
        yield conn


def fixture_repo(conn, nested=False):
    tid = kb.create_task(conn, title="implement fixture")
    ws = kbw.resolve_workspace(kb.get_task(conn, tid))
    repo = ws / "repo" if nested else ws
    repo.mkdir(exist_ok=True)
    git(repo, "init", "-b", "main")
    git(repo, "config", "user.name", "Test")
    git(repo, "config", "user.email", "test@example.invalid")
    (repo / "code.py").write_text("value = 1\n")
    (repo / ".gitignore").write_text("ignored.txt\n")
    git(repo, "add", ".")
    git(repo, "commit", "-m", "base")
    remote = Path.home() / f"{tid}.git"
    git(repo, "init", "--bare", str(remote))
    git(repo, "remote", "add", "origin", str(remote))
    git(repo, "push", "origin", "HEAD:main")
    kbw.set_workspace_path(conn, tid, ws)
    return tid, ws, repo


def _remote_branch(tid):
    remote = Path.home() / f"{tid}.git"
    return subprocess.run(
        ["git", "-C", str(remote), "rev-parse", "--verify", "-q", f"refs/heads/kanban-survivor/{tid}"],
        capture_output=True,
    ).stdout.decode().strip()


def test_archive_pushes_not_pushed_survivor_and_comments_ref(board, tmp_path):
    tid, ws, repo = fixture_repo(board)
    base = git(repo, "rev-parse", "HEAD")
    (repo / "code.py").write_text("value = 2\n")
    (repo / "design.md").write_text("the exhaustion design\n")
    (repo / "ignored.txt").write_text("must not be pushed")
    assert kb.archive_task(board, tid)
    assert ws.exists()  # git data keeps the tree (t_75cd16e1)
    survivor = json.loads(board.execute(
        "SELECT survivor FROM task_workspace_survivors WHERE task_id = ?", (tid,)).fetchone()[0])
    assert survivor["kind"] == "patch" and survivor["notice"] == "NOT PUSHED"
    sha = _remote_branch(tid)
    assert sha, "NOT PUSHED survivor was only attached, never pushed"
    remote = Path.home() / f"{tid}.git"
    assert git(remote, "rev-parse", f"{sha}^") == base
    assert git(remote, "show", f"{sha}:code.py") == "value = 2"
    assert git(remote, "show", f"{sha}:design.md") == "the exhaustion design"
    assert "ignored.txt" not in git(remote, "ls-tree", "--name-only", sha)
    comments = [c.body for c in kb.list_comments(board, tid) if c.author == "kanban"]
    assert any(f"kanban-survivor/{tid} @ {sha}" in body for body in comments), comments
    events = [json.loads(r[0]) for r in board.execute(
        "SELECT payload FROM task_events WHERE task_id = ? AND kind = 'workspace_survivor_pushed'",
        (tid,))]
    assert [e["pushed"][0]["sha"] for e in events] == [sha]
    # The patch attachment is still recorded alongside the pushed ref.
    assert any(a.filename == "implementation.patch" for a in kb.list_attachments(board, tid))


def test_done_card_is_not_pushed(board):
    tid, ws, repo = fixture_repo(board)
    (repo / "code.py").write_text("value = 2\n")
    assert kb.complete_task(board, tid, metadata={"changed_files": ["code.py"]})
    assert ws.exists()  # git data keeps the tree (t_75cd16e1)
    assert _remote_branch(tid) == ""


def test_published_clean_workspace_is_not_pushed(board):
    tid, ws, repo = fixture_repo(board)
    assert kb.archive_task(board, tid)
    assert _remote_branch(tid) == ""


def test_push_failure_is_commented_and_never_blocks(board, monkeypatch):
    tid, ws, repo = fixture_repo(board)
    git(repo, "remote", "set-url", "--push", "origin", str(Path.home() / "missing.git"))
    (repo / "code.py").write_text("value = 2\n")
    assert kb.archive_task(board, tid)
    assert ws.exists()  # git data keeps the tree (t_75cd16e1)
    assert any("survivor push FAILED" in c.body for c in kb.list_comments(board, tid))


def _record_git_argv(monkeypatch):
    """Record every survivor git argv; the remote URL (which may carry a token) must not be in one."""
    import hermes_cli.kanban_survivor as survivor
    real_git, calls = survivor._git, []

    def recording_git(repo, *args, **kwargs):
        calls.append(args)
        return real_git(repo, *args, **kwargs)

    monkeypatch.setattr(survivor, "_git", recording_git)
    return calls


def _assert_url_off_argv(calls, url):
    network = [args for args in calls if {"push", "ls-remote"} & set(args)]
    assert network, calls
    assert all(url not in str(arg) for args in network for arg in args), network


def test_archive_push_keeps_remote_url_out_of_argv(board, monkeypatch):
    """Prism 4a6b4c68639b class: a credential-bearing push URL in argv is readable in process listings."""
    tid, ws, repo = fixture_repo(board)
    url = str(Path.home() / f"{tid}.git")
    (repo / "code.py").write_text("value = 2\n")
    calls = _record_git_argv(monkeypatch)
    assert kb.archive_task(board, tid)
    assert _remote_branch(tid), "survivor push did not land"
    _assert_url_off_argv(calls, url)


def test_oversize_push_keeps_remote_url_out_of_argv(board, monkeypatch):
    import hermes_cli.kanban_survivor as survivor
    tid, ws, repo = fixture_repo(board)
    url = str(Path.home() / f"{tid}.git")
    (repo / "code.py").write_text("value = 2\n")
    calls = _record_git_argv(monkeypatch)
    ref, why = survivor._push_oversize(repo, ".", tid, ws)
    assert why is None and ref["sha"] == _remote_branch(tid)
    _assert_url_off_argv(calls, url)


@pytest.mark.parametrize("key", ["pushurl", "url"])
def test_push_ignores_preconfigured_alias_on_the_workspace_repo(board, key):
    """Prism 5845609f8e2a: a ``remote.<alias>.pushurl``/``url`` already in the repo config must not
    redirect or add a destination to the survivor push."""
    tid, ws, repo = fixture_repo(board)
    decoy = Path.home() / f"{tid}-decoy.git"
    git(repo, "init", "--bare", str(decoy))
    git(repo, "config", f"remote.kanban-survivor-push.{key}", str(decoy))
    (repo / "code.py").write_text("value = 2\n")
    assert kb.archive_task(board, tid)
    assert _remote_branch(tid), "survivor push did not reach the intended remote"
    leaked = subprocess.run(["git", "-C", str(decoy), "for-each-ref", "refs/heads/"],
                            capture_output=True).stdout.decode().strip()
    assert not leaked, leaked


def _fake_remote_https(tmp_path, monkeypatch):
    """Swap ``git-remote-https`` for a fake that logs its argv and asks ``git credential fill`` what
    the transport would be given for the host in the URL it was handed. Nothing leaves the host.
    Global config holds one unscoped helper, standing in for the user's own inherited helpers."""
    real = subprocess.run(["git", "--exec-path"], capture_output=True, check=True).stdout.decode().strip()
    exec_dir, log = tmp_path / "exec", tmp_path / "helper.log"
    exec_dir.mkdir()
    for name in os.listdir(real):
        if name != "git-remote-https":
            os.symlink(os.path.join(real, name), exec_dir / name)
    helper = exec_dir / "git-remote-https"
    helper.write_text(
        "#!/bin/sh\n"
        f"echo \"argv: $*\" >> '{log}'\n"
        "rest=${2#*://}; host=${rest%%/*}\n"
        "printf 'protocol=https\\nhost=%s\\n\\n' \"$host\" | git credential fill"
        f" >> '{log}' 2>&1\n"
        "exit 1\n")
    helper.chmod(0o755)
    gitconfig = tmp_path / "global.gitconfig"
    gitconfig.write_text("[credential]\n\thelper = \"!f() { echo username=inherited; echo password=inherited-pw; }; f\"\n")
    monkeypatch.setenv("GIT_EXEC_PATH", str(exec_dir))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(gitconfig))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_TERMINAL_PROMPT", "0")
    monkeypatch.delenv("GIT_ASKPASS", raising=False)
    monkeypatch.delenv("SSH_ASKPASS", raising=False)
    repo = tmp_path / "r"
    git(tmp_path, "init", "-q", str(repo))
    git(repo, "-c", "user.name=T", "-c", "user.email=t@example.invalid", "commit", "-q", "--allow-empty", "-m", "x")
    return repo, log


@pytest.mark.parametrize("userinfo, want", [
    ("reviewer:dummy-token", ["username=reviewer", "password=dummy-token"]),
    ("dummy-token", ["username=dummy-token"]),
    ("re%40viewer:p%3Ass", ["username=re@viewer", "password=p:ss"]),
])
def test_https_push_keeps_token_out_of_remote_helper_argv(tmp_path, monkeypatch, userinfo, want):
    """Prism 5845609f8e2a round 2: git hands the resolved URL to ``git-remote-https`` as argv, so the
    URL given to git must carry no userinfo; the credential reaches the transport through a
    credential helper that reads it from the environment, ahead of any inherited helper."""
    import hermes_cli.kanban_survivor as survivor
    repo, log = _fake_remote_https(tmp_path, monkeypatch)
    url = f"https://{userinfo}@127.0.0.1:9/repo.git"
    result = survivor._url_git(repo, url, "push", "--force", "--no-verify", "HEAD:refs/heads/x",
                               check=False, timeout=20)
    assert result.returncode != 0
    text = log.read_text()
    argv = [line for line in text.splitlines() if line.startswith("argv: ")]
    assert argv and argv[0].endswith(" https://127.0.0.1:9/repo.git"), text
    secret = userinfo.split(":")[-1]
    assert secret not in "\n".join(argv), argv
    filled = text.splitlines()
    assert all(line in filled for line in want), text
    assert "username=inherited" not in filled, text


def test_https_push_token_is_not_offered_to_an_insteadof_host(tmp_path, monkeypatch):
    """Prism 5dc9df23effa: the helper is scoped to the original scheme://host, so an ``insteadOf``
    rule that rewrites the stripped URL to another authority never gets the token."""
    import hermes_cli.kanban_survivor as survivor
    repo, log = _fake_remote_https(tmp_path, monkeypatch)
    (tmp_path / "global.gitconfig").write_text("")
    git(repo, "config", "url.https://127.0.0.1:10/.insteadOf", "https://127.0.0.1:9/")
    url = "https://reviewer:dummy-token@127.0.0.1:9/repo.git"
    result = survivor._url_git(repo, url, "push", "--force", "--no-verify", "HEAD:refs/heads/x",
                               check=False, timeout=20)
    assert result.returncode != 0
    text = log.read_text()
    assert " https://127.0.0.1:10/repo.git" in text, text
    assert "dummy-token" not in text and "username=" not in text, text
