"""A done card's tree whose only dirt is probe residue is removed; real edits still hold (t_71ed4ae8).

kanban/logs/workspace-deletions.log held ~910 `survivor-held-workspace` + ~590 remote refusals because
`remove_workspace_dir` counted __pycache__ / .venv / .pytest_cache as unpreserved work. Residue is now
rmtree'd with the tree (never preserved); tracked edits, non-residue untracked files, stashes, unpushed
commits and skip-worktree / assume-unchanged flags still hold, locally and in the remote ssh proof.
"""
import ast
import os
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_workspace as kbw
from hermes_cli import kanban_survivor as ks


_RUN = subprocess.run  # the remote fixture patches subprocess.run module-wide
_SHIPPED = ks._REMOTE_PROOF  # the db fixture widens G for its bare remotes; this is the real one


def git(repo, *args):
    return _RUN(["git", "-C", str(repo), *args], stdin=subprocess.DEVNULL,
                          capture_output=True, check=True).stdout.decode().strip()


def residue(repo):
    (repo / "pkg" / "__pycache__").mkdir(parents=True)
    (repo / "pkg" / "__pycache__" / "code.cpython-312.pyc").write_bytes(b"\x00pyc")
    (repo / ".venv" / "bin").mkdir(parents=True)
    (repo / ".venv" / "bin" / "python").write_text("#!venv\n")
    (repo / ".venv" / "pyvenv.cfg").write_text("home = /usr/bin\n")
    (repo / ".pytest_cache").mkdir()
    (repo / ".pytest_cache" / "README.md").write_text("cache\n")
    (repo / "stray.pyc").write_bytes(b"\x00")


def make_repo(repo, remote):
    repo.mkdir(parents=True, exist_ok=True)
    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "user.name", "T")
    git(repo, "config", "user.email", "t@example.invalid")
    (repo / "code.py").write_text("value = 1\n")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "base")
    git(repo, "init", "-q", "--bare", str(remote))
    git(repo, "remote", "add", "origin", str(remote))
    git(repo, "push", "-q", "origin", "HEAD:main")
    git(repo, "fetch", "-q", "origin")


# ------------------------------------------------------------------ local proof (complete -> cleanup)

@pytest.fixture
def board(tmp_path, monkeypatch):
    monkeypatch.setattr(ks, "_temporary_roots", lambda: [tmp_path / "temporary"])
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    with kb.connect_closing() as conn:
        yield conn


def local_card(conn):
    tid = kb.create_task(conn, title="residue fixture")
    ws = kbw.resolve_workspace(kb.get_task(conn, tid))
    make_repo(ws, Path.home() / f"{tid}.git")
    kbw.set_workspace_path(conn, tid, ws)
    return tid, ws


def test_local_residue_is_not_saved_as_a_patch(board):
    tid, ws = local_card(board)
    residue(ws)
    assert kb.complete_task(board, tid)
    assert ws.exists()  # git data keeps the tree (t_75cd16e1)
    survivor = kb.latest_run(board, tid).metadata["survivor"]
    assert survivor["kind"] == "ref"  # residue is never preserved as a patch
    assert not kb.list_attachments(board, tid)


def test_local_mutation_without_residue_branch_holds(board, monkeypatch):
    """Mutation: with the residue classifier dropped, the same fixture is captured as work again."""
    monkeypatch.setattr(ks, "_is_residue", lambda path: False)
    tid, ws = local_card(board)
    residue(ws)
    assert kb.complete_task(board, tid)
    assert kb.latest_run(board, tid).metadata["survivor"]["kind"] == "patch"


@pytest.mark.parametrize("dirt", ["tracked", "untracked_py", "skip_worktree", "pycache_named_file"])
def test_local_real_edit_beside_residue_is_not_clean(board, dirt):
    tid, ws = local_card(board)
    residue(ws)
    if dirt == "tracked":
        (ws / "code.py").write_text("value = 2\n")
    elif dirt == "untracked_py":
        (ws / "notes.py").write_text("keep me\n")
    elif dirt == "skip_worktree":
        git(ws, "update-index", "--skip-worktree", "code.py")
        (ws / "code.py").write_text("hidden = 1\n")
    else:
        (ws / "__pycache__").write_text("a FILE named like a residue dir\n")
    assert not ks._residue_only(ws)
    kb.complete_task(board, tid)
    survivor = kb.latest_run(board, tid).metadata.get("survivor") or {}
    assert survivor.get("kind") != "ref", survivor


# ------------------------------------------------------------------ git data keeps a local tree (t_75cd16e1)

def _loose_card(conn):
    tid = kb.create_task(conn, title="loose fixture")
    ws = kbw.resolve_workspace(kb.get_task(conn, tid))
    (ws / "notes.md").write_text("scratch\n")
    kbw.set_workspace_path(conn, tid, ws)
    return tid, ws


def _held_reason(conn, tid):
    row = conn.execute("SELECT held_reason FROM task_workspace_survivors WHERE task_id=?", (tid,)).fetchone()
    return (row and row[0]) or ""


@pytest.mark.parametrize("shape", ["clean", "branch", "tag", "stash"])
def test_completion_keeps_a_checkout(board, shape):
    """HEAD is pushed and the tree is clean, so the capture saves nothing. Main deleted the side branch, the tag's
    commit and the stash unseen; now every checkout stays, so the shapes pass whatever they hold."""
    tid, ws = local_card(board)
    if shape == "stash":
        (ws / "code.py").write_text("stashed = 1\n")
        git(ws, "stash", "-q")
    elif shape != "clean":
        git(ws, "checkout", "-q", "-b", "side")
        (ws / "code.py").write_text("side = 1\n")
        git(ws, "commit", "-qam", "side")
        git(ws, "checkout", "-q", "main")
        if shape == "tag":
            git(ws, "tag", "keep", "side")
            git(ws, "branch", "-qD", "side")
    assert kb.complete_task(board, tid, summary="done")
    assert (ws / "code.py").exists() and "git checkout: ." in _held_reason(board, tid)


@pytest.mark.parametrize("shape,why", [
    ("derived", "git checkout: node_modules/pkg"), ("gitfile", "git checkout: x"), ("symlink", "git checkout: x"),
    ("bare", "bare git repository: x"), ("bundle", "git objects: x/a.bundle"), ("unreadable", "unreadable: ")])
def test_removal_finds_git_data_by_file_name_and_runs_nothing(board, tmp_path, monkeypatch, shape, why):
    tid, ws = _loose_card(board)
    x = ws / ("node_modules/pkg" if shape == "derived" else "x")
    x.mkdir(parents=True)
    hook, ran = tmp_path / "hook.sh", tmp_path / "ran"
    hook.write_text(f"#!/bin/sh\ntouch {ran}\n")
    hook.chmod(0o755)
    if shape == "derived":  # the capture does not look here, and `git status` would start its program
        make_repo(x, tmp_path / "inner.git")
        git(x, "config", "core.fsmonitor", str(hook))
        ran.unlink(missing_ok=True)
    elif shape == "gitfile":
        (x / ".git").write_text("gitdir: /elsewhere\n")
    elif shape == "symlink":
        (x / ".git").symlink_to("/nowhere")
    elif shape == "bare":
        git(x, "init", "-q", "--bare")
    elif shape == "bundle":
        (x / "a.bundle").write_bytes(b"# v2 git bundle\n")
    else:
        real = os.scandir

        def scandir(path):
            if Path(path) == x:
                raise PermissionError(13, "Permission denied", str(x))
            return real(path)
        monkeypatch.setattr(ks.os, "scandir", scandir)
    board.execute("UPDATE tasks SET status='done' WHERE id=?", (tid,))
    board.commit()
    calls = []
    monkeypatch.setattr(ks, "_git", lambda repo, *a, **kw: calls.append(a))
    assert not ks.remove_workspace_dir(board, tid, ws)
    assert x.exists() and why in _held_reason(board, tid)
    assert not calls and not ran.exists()


def test_a_tree_without_git_data_is_still_removed(board):
    tid, ws = _loose_card(board)
    (ws / "cache").mkdir()
    (ws / "cache" / ".git").touch()  # uv drops an empty one in its cache
    assert kb.complete_task(board, tid, summary="done")
    assert not ws.exists(), _held_reason(board, tid)


def test_a_clone_made_during_the_capture_is_kept(board, monkeypatch):
    tid, ws = _loose_card(board)
    real = ks.preserve

    def preserve(*a, **kw):
        out = real(*a, **kw)
        git(ws, "init", "-q", "late")
        return out
    monkeypatch.setattr(ks, "preserve", preserve)
    assert not ks.remove_workspace_dir(board, tid, ws)
    assert (ws / "late" / ".git").is_dir() and "git checkout: late" in _held_reason(board, tid)


def test_files_an_enclosing_repository_tracks_are_kept(board):
    """The tree itself holds no git data; the repository above it does, and it tracks a file here."""
    tid, ws = _loose_card(board)
    git(ws.parent, "init", "-q")
    git(ws.parent, "add", f"{ws.name}/notes.md")
    git(ws.parent, "-c", "user.name=T", "-c", "user.email=t@example.invalid", "commit", "-qm", "tracked")
    assert not ks.remove_workspace_dir(board, tid, ws)
    assert (ws / "notes.md").exists()


# ------------------------------------------------------------------ pool hosts (python -c over ssh)

@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    c = sqlite3.connect(":memory:", isolation_level=None)
    c.row_factory = sqlite3.Row
    c.executescript(kb.SCHEMA_SQL)
    c.execute("INSERT INTO tasks(id,title,assignee,status,created_at,workspace_path,origin_host,body) "
              "VALUES('t_11111111','t','alpha','done',1,'/missing','ace-media','requires: none')")
    # Execute the exact remote payload locally, not a synthesized result.
    monkeypatch.setattr(ks.subprocess, "run", lambda argv, **kw: _RUN(shlex.split(argv[-1]), **kw))
    # The proof certifies only GitHub remotes (t_f47e4e3f); these remotes are bare repos under tmp_path, so this
    # text copy of the proof also accepts that prefix. The shipped proof has no hook that widens G.
    g = "G=('https://github.com/',"
    assert ks._REMOTE_PROOF.count(g) == 1
    monkeypatch.setattr(ks, "_REMOTE_PROOF", ks._REMOTE_PROOF.replace(g, g + repr(str(tmp_path) + "/") + ","))
    yield c
    c.close()


HOST = SimpleNamespace(name="fixture", target="unused", ssh_port=22)


def remote_ws(tmp_path):
    ws = tmp_path / "ws"
    make_repo(ws, tmp_path / "origin.git")
    return ws


def _probe(db, ws):
    """The hand-over probe's verdict on ``ws``; a refusal is recorded so ``_held`` can read it."""
    proc = _RUN([sys.executable, "-c", ks._REMOTE_PROOF, str(ws)], capture_output=True, text=True, timeout=60)
    if proc.returncode:
        ks._hold(db, "t_11111111", proc.stderr)
    return proc.returncode == 0


def _held(db):
    return db.execute("SELECT held_reason FROM task_workspace_survivors").fetchone()[0]


def _hook(tmp_path):
    hook = tmp_path / "hook.sh"
    hook.write_text(f"#!/bin/sh\ntouch {tmp_path / 'ran'}\n")
    hook.chmod(0o755)
    return hook


# --- removal on a pool host: the same file rule, then rmdir (t_75cd16e1)

@pytest.mark.parametrize("shape,why", [
    ("clean", "git checkout: ."), ("nested", "git checkout: a/b"), ("bare", "bare git repository: a/b"),
    ("bundle", "git objects: a/b/x.bundle"), ("file", "unpreserved scratch files"),
    ("link", "unpreserved scratch files"), ("process", "a live process works"), ("empty", "")])
def test_pool_host_removes_only_empty_directories(db, tmp_path, shape, why):
    """A clean pushed checkout stays too, and no git runs there: a remote NAMED as an ``--upload-pack`` option and
    a configured fsmonitor both start nothing."""
    ws, proc = tmp_path / "pool" / "ws", None
    inner = ws / "a" / "b"
    if shape == "clean":
        make_repo(ws, tmp_path / "origin.git")
        hook = _hook(tmp_path)
        git(ws, "config", f"remote.--upload-pack={hook}.url", str(tmp_path / "origin.git"))
        git(ws, "config", "core.fsmonitor", str(hook))
    else:
        inner.mkdir(parents=True)
    if shape == "nested":
        git(inner, "init", "-q")
    elif shape == "bare":
        git(inner, "init", "-q", "--bare")
    elif shape == "bundle":
        (inner / "x.bundle").touch()
    elif shape == "file":
        (inner / "only.txt").write_text("ONLY COPY\n")
    elif shape == "link":
        (inner / "out").symlink_to(tmp_path)
    elif shape == "process":
        proc = subprocess.Popen(["sleep", "60"], cwd=inner)
    try:
        removed = ks.remove_workspace_dir(db, "t_11111111", ws, remote_host=HOST)
    finally:
        if proc:
            proc.kill()
            proc.wait()
    assert removed is (shape == "empty") and ws.exists() is not removed
    assert not (tmp_path / "ran").exists()
    assert removed or why in _held(db), _held(db)


def test_pool_host_keeps_a_file_that_lands_after_the_check(db, tmp_path, monkeypatch):
    ws = tmp_path / "ws"
    (ws / "a").mkdir(parents=True)
    anchor = "    if not held:\n"
    assert ks._REMOTE_REMOVE.count(anchor) == 1
    monkeypatch.setattr(ks, "_REMOTE_REMOVE", ks._REMOTE_REMOVE.replace(
        anchor, anchor + "        open(p + '/a/late', 'w').close()\n"))
    assert not ks.remove_workspace_dir(db, "t_11111111", ws, remote_host=HOST)
    assert (ws / "a" / "late").exists() and "removal failed" in _held(db)


def test_pool_host_removal_stays_inside_the_tree_when_a_parent_becomes_a_link(db, tmp_path, monkeypatch):
    ws, other = tmp_path / "ws", tmp_path / "other"
    (ws / "a" / "b").mkdir(parents=True)
    (other / "b").mkdir(parents=True)
    anchor = "    if not held:\n"
    assert ks._REMOTE_REMOVE.count(anchor) == 1
    monkeypatch.setattr(ks, "_REMOTE_REMOVE", ks._REMOTE_REMOVE.replace(anchor, anchor + f'''\
        real = os.rmdir
        def rmdir(*a, **k):
            os.rmdir = real
            os.rename(p + '/a', p + '/moved')
            os.symlink({str(other)!r}, p + '/a')
            real(*a, **k)
        os.rmdir = rmdir
'''))
    assert not ks.remove_workspace_dir(db, "t_11111111", ws, remote_host=HOST)
    assert (other / "b").is_dir() and "removal failed" in _held(db)


@pytest.mark.parametrize("old,new", [("os.listdir('/proc')", "['self']"), ("'/proc/self'", "'/nonexistent'")])
def test_pool_host_without_a_process_answer_keeps_the_tree(db, tmp_path, monkeypatch, old, new):
    ws = tmp_path / "ws"
    ws.mkdir()
    broken = ks._REMOTE_REMOVE.replace(old, new).replace("'lsof'", "'no-such-lsof'")
    assert broken.count(new) == 1
    monkeypatch.setattr(ks, "_REMOTE_REMOVE", broken)
    if "listdir" in old:  # /proc is there, but nothing in it could be read
        monkeypatch.setattr(ks, "_REMOTE_REMOVE", broken.replace("'/proc/' + x + '/cwd'", "'/nonexistent'").replace("['self']", "['1']"))
    assert not ks.remove_workspace_dir(db, "t_11111111", ws, remote_host=HOST) and ws.is_dir()


# --- the hand-over probe (kanban_worktree_port.probe_clone): it answers, it never removes

def test_probe_does_not_read_a_remote_name_as_an_option(db, tmp_path):
    ws, hook = remote_ws(tmp_path), _hook(tmp_path)
    git(ws, "tag", "t", git(ws, "commit-tree", "HEAD^{tree}", "-m", "off every branch"))
    git(ws, "config", f"remote.--upload-pack={hook}.url", str(tmp_path / "origin.git"))
    assert not _probe(db, ws)
    assert not (tmp_path / "ran").exists()


def test_probe_passes_a_residue_only_tree(db, tmp_path):
    ws = remote_ws(tmp_path)
    residue(ws)
    (ws / ".gitignore").write_text("node_modules/\n")  # ignored residue (!!) also counts
    git(ws, "add", ".gitignore")
    git(ws, "commit", "-qm", "ignore")
    git(ws, "push", "-q", "origin", "HEAD:main")
    (ws / "node_modules" / "x").mkdir(parents=True)
    (ws / "node_modules" / "x" / "index.js").write_text("1\n")
    assert _probe(db, ws)
    assert ws.exists()  # it answers, it removes nothing


@pytest.mark.parametrize("dirt", ["tracked", "untracked_py", "ignored_env", "skip_worktree", "stash"])
def test_remote_real_dirt_beside_residue_holds(db, tmp_path, dirt):
    ws = remote_ws(tmp_path)
    residue(ws)
    if dirt == "tracked":
        (ws / "code.py").write_text("value = 2\n")
    elif dirt == "untracked_py":
        (ws / "notes.py").write_text("keep me\n")
    elif dirt == "ignored_env":
        (ws / ".git" / "info" / "exclude").write_text(".env\n")
        (ws / ".env").write_text("not residue\n")
    elif dirt == "skip_worktree":
        git(ws, "update-index", "--skip-worktree", "code.py")
        (ws / "code.py").write_text("hidden = 1\n")
    else:
        (ws / "code.py").write_text("stashed = 1\n")
        git(ws, "stash", "-q")
    assert not _probe(db, ws)
    assert (ws / "code.py").exists()


def _commit(repo):
    (repo / "code.py").write_text("only = 1\n")
    git(repo, "-c", "user.name=T", "-c", "user.email=t@example.invalid", "commit", "-qam", "only copy")


@pytest.mark.parametrize("shape,why", [
    ("branch", "a branch, tag or stash has none"), ("tag", "a branch, tag or stash has none"),
    ("stash_ref", "a branch, tag or stash has none"), ("submodule", "unsupported:submodules"),
    ("embedded_repo", "unsupported:submodules"), ("worktree", "linked worktree"),
    ("relative_worktree", "linked worktree")])
def test_remote_only_copy_of_a_commit_holds(db, tmp_path, shape, why):
    """t_343105f1: a clean tree whose HEAD is pushed can still hold the only copy of other commits."""
    ws, bare = remote_ws(tmp_path), tmp_path / "origin.git"
    if shape in ("branch", "tag", "stash_ref"):
        # pushed once, then the remote branch was deleted: the tracking ref here is stale
        git(ws, "checkout", "-q", "-b", "side")
        _commit(ws)
        git(ws, "push", "-q", "origin", "side")
        git(ws, "checkout", "-q", "main")
        git(bare, "update-ref", "-d", "refs/heads/side")
        if shape != "branch":
            git(ws, "update-ref", "refs/tags/keep" if shape == "tag" else "refs/stash", "side")
            git(ws, "branch", "-qD", "side")
        assert git(ws, "rev-parse", "origin/side").strip()
    elif shape == "submodule":
        make_repo(tmp_path / "lib", tmp_path / "lib.git")
        git(tmp_path / "lib.git", "symbolic-ref", "HEAD", "refs/heads/main")
        git(ws, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(tmp_path / "lib.git"), "sub")
        _commit(ws / "sub")
    elif shape == "embedded_repo":  # a gitlink with no .gitmodules and no .git/modules
        make_repo(ws / "sub", tmp_path / "lib.git")
        _commit(ws / "sub")
    else:
        other = tmp_path / "elsewhere"
        git(ws, "worktree", "add", "-q", "--detach", str(other))
        if shape == "relative_worktree":  # git worktree.useRelativePaths
            link = ws / ".git" / "worktrees" / "elsewhere"
            (link / "gitdir").write_text(os.path.relpath(other / ".git", link) + "\n")
    if (ws / "sub").exists():
        git(ws, "add", ".")
        git(ws, "commit", "-qm", "sub")
        git(ws, "push", "-q", "origin", "HEAD:main")
    assert git(ws, "status", "--porcelain").strip() == ""
    assert not _probe(db, ws)
    assert (ws / "code.py").exists()
    held = db.execute("SELECT held_reason FROM task_workspace_survivors").fetchone()[0]
    assert why in held, held


def test_probe_passes_clean_side_refs_and_a_gone_worktree(db, tmp_path):
    """Control for the keep rule: live side branch, tag, pruned worktree and a reflog-only commit do not hold."""
    ws = remote_ws(tmp_path)
    _commit(ws)
    git(ws, "reset", "-q", "--hard", "HEAD~1")
    git(ws, "checkout", "-q", "-b", "side")
    git(ws, "commit", "-q", "--allow-empty", "-m", "side")
    git(ws, "push", "-q", "origin", "side")
    git(ws, "tag", "-a", "-m", "x", "local-tag", "side")
    git(ws, "checkout", "-q", "main")
    git(ws, "worktree", "add", "-q", "--detach", str(tmp_path / "elsewhere"))
    shutil.rmtree(tmp_path / "elsewhere")
    assert _probe(db, ws)
    assert ws.exists()  # it answers, it removes nothing


@pytest.mark.parametrize("state", ["rebase", "am", "merge_autostash"])
def test_remote_operation_in_progress_holds(db, tmp_path, state):
    """t_e115e535: a stopped `rebase --autostash` is clean and pushed; the edits live only in .git/rebase-merge."""
    ws = remote_ws(tmp_path)
    (ws / "code.py").write_text("value = 2\n")
    git(ws, "commit", "-qam", "second")
    git(ws, "push", "-q", "origin", "HEAD:main")
    if state == "rebase":
        (ws / "code.py").write_text("ONLY COPY\n")
        git(ws, "-c", "sequence.editor=echo break >", "rebase", "-q", "-i", "--autostash", "HEAD~1")
        assert (ws / ".git" / "rebase-merge" / "autostash").exists()
        assert git(ws, "stash", "list") == ""
    elif state == "am":
        (ws / ".git" / "rebase-apply").mkdir()
    else:
        (ws / ".git" / "MERGE_AUTOSTASH").write_text(git(ws, "rev-parse", "HEAD") + "\n")
    assert git(ws, "status", "--porcelain") == ""
    assert not _probe(db, ws)
    assert (ws / "code.py").exists() and "is in progress" in _held(db)


def test_remote_core_worktree_elsewhere_holds(db, tmp_path):
    """t_e115e535: with core.worktree elsewhere, `git status` never sees the loose files in this tree."""
    ws, other = remote_ws(tmp_path), tmp_path / "elsewhere"
    other.mkdir()
    shutil.copy(ws / "code.py", other / "code.py")
    (ws / "only.txt").write_text("ONLY COPY\n")
    git(ws, "config", "core.worktree", str(other))
    assert git(ws, "status", "--porcelain") == ""
    assert not _probe(db, ws)
    assert (ws / "only.txt").exists() and "unsupported:core_worktree" in _held(db)
    (ws / "only.txt").unlink()
    git(ws, "config", "core.worktree", str(ws))  # control: names this very tree
    assert _probe(db, ws)


@pytest.mark.parametrize("shape", ["blob", "tree", "annotated_blob", "odd_name"])
def test_remote_tag_on_unpushed_object_holds_until_pushed(db, tmp_path, shape):
    """t_e115e535: rev-list skips a ref that names no commit, so the commit rule never saw such a tag."""
    ws = remote_ws(tmp_path)
    (ws / "only.txt").write_text("ONLY COPY\n")
    git(ws, "add", "only.txt")
    name = "x\u00a0commit" if shape == "odd_name" else "keep"  # Prism ace0d9b7823b: str.split() cuts here
    sha = git(ws, "write-tree") if shape == "tree" else git(ws, "rev-parse", ":only.txt")
    git(ws, "rm", "-qf", "only.txt")
    git(ws, "tag", *(["-a", "-m", "x"] if shape == "annotated_blob" else []), name, sha)
    git(ws, "remote", "add", "two", str(tmp_path / "two.git"))
    git(ws, "init", "-q", "--bare", str(tmp_path / "two.git"))
    assert git(ws, "status", "--porcelain") == ""
    assert not _probe(db, ws)
    assert (ws / "code.py").exists() and "a branch, tag or stash has none" in _held(db)
    git(ws, "push", "-q", "two", f"refs/tags/{name}")  # control: any one remote advertising it is enough
    assert _probe(db, ws)


def test_remote_timeout_is_recorded_as_unknown(db, tmp_path, monkeypatch):
    """t_e115e535: a dead ssh client does not stop the proof on the host, so the record must not say it failed."""
    def timeout(argv, **kw):
        raise subprocess.TimeoutExpired(argv, 60)
    monkeypatch.setattr(ks.subprocess, "run", timeout)
    assert not ks.remove_workspace_dir(db, "t_11111111", remote_ws(tmp_path), remote_host=HOST)
    assert "outcome unknown" in _held(db)


def test_remote_skip_worktree_edit_with_clean_status_holds(db, tmp_path):
    """Prism 49a3a3d4127d: the flag check must not depend on `status` being non-empty. A tree whose only
    change hides behind --skip-worktree reports an EMPTY status, and the old proof deleted it."""
    ws = remote_ws(tmp_path)
    git(ws, "update-index", "--skip-worktree", "code.py")
    (ws / "code.py").write_text("hidden = 1\n")
    assert git(ws, "status", "--porcelain").strip() == ""
    assert not _probe(db, ws)
    assert (ws / "code.py").read_text() == "hidden = 1\n"


def test_remote_dot_git_symlink_holds(db, tmp_path):
    """Prism 93928f6bdfed: a `.git` that is a symlink (a redirected or half-registered worktree) is not a
    plain dir; `.exists()` on a dangling link is False and the old proof treated the tree as a non-repo."""
    ws = remote_ws(tmp_path)
    real = ws / ".git"
    moved = tmp_path / "moved-gitdir"
    real.rename(moved)
    real.symlink_to(moved)
    assert not _probe(db, ws)
    assert ws.exists() and (ws / "code.py").exists()
    moved.rename(tmp_path / "gone-gitdir")          # now dangling: still not a deletable tree
    assert not _probe(db, ws)
    assert ws.exists()


def test_remote_mutation_without_residue_branch_holds(db, tmp_path, monkeypatch):
    """Mutation: the remote proof with its residue test removed holds the residue fixture again."""
    script = ks._REMOTE_PROOF
    mutant = script.replace("r[:2] in('??','!!') and res(r[3:])", "False")
    assert mutant != script
    monkeypatch.setattr(ks, "_REMOTE_PROOF", mutant)
    ws = remote_ws(tmp_path)
    residue(ws)
    assert not _probe(db, ws)
    assert ws.exists()


# ------------------------------------------------------------------ nested repo under a residue dir

def nested_repo(ws, tmp_path, unpushed):
    """A vendored checkout / editable install inside .venv: its own repo, optionally with work."""
    inner = ws / ".venv" / "src" / "vendored"
    make_repo(inner, tmp_path / f"inner-{unpushed}.git")
    if unpushed:
        (inner / "code.py").write_text("value = 2\n")
        git(inner, "commit", "-qam", "unpushed work")
    return inner


@pytest.mark.parametrize("unpushed", [True, False])
def test_local_residue_dir_holding_a_nested_repo_is_held(board, tmp_path, unpushed):
    tid, ws = local_card(board)
    residue(ws)
    inner = nested_repo(ws, tmp_path, unpushed)
    assert not ks._residue_only(ws)
    kb.complete_task(board, tid)
    survivor = kb.latest_run(board, tid).metadata.get("survivor") or {}
    assert survivor.get("kind") != "ref", survivor
    assert (inner / ".git").exists()  # Prism 324b848c219b: the cleanup refuses, the inner repo survives
    assert not ks.remove_workspace_dir(board, tid, ws)
    assert (inner / ".git").exists()


def test_local_residue_without_nested_repo_is_only_residue(board):
    tid, ws = local_card(board)
    residue(ws)
    (ws / ".venv" / "src" / "vendored").mkdir(parents=True)
    (ws / ".venv" / "src" / "vendored" / "code.py").write_text("plain file, no .git\n")
    assert ks._residue_only(ws)


@pytest.mark.parametrize("ignored", [False, True])
def test_remote_residue_dir_holding_a_nested_repo_is_held(db, tmp_path, ignored):
    ws = remote_ws(tmp_path)
    residue(ws)
    if ignored:  # `!! .venv/` is reported collapsed; the walk must still find the nested .git
        (ws / ".git" / "info" / "exclude").write_text(".venv/\n")
    inner = nested_repo(ws, tmp_path, unpushed=True)
    assert not _probe(db, ws)
    assert (inner / ".git").exists()


def test_probe_passes_residue_without_a_nested_repo(db, tmp_path):
    ws = remote_ws(tmp_path)
    residue(ws)
    (ws / ".git" / "info" / "exclude").write_text(".venv/\n")
    (ws / ".venv" / "src" / "vendored").mkdir(parents=True)
    (ws / ".venv" / "src" / "vendored" / "code.py").write_text("plain file, no .git\n")
    assert _probe(db, ws)
    assert ws.exists()  # it answers, it removes nothing


# ------------------------------------------------------------------ follow-up safety regressions

@pytest.mark.parametrize("bare", [False, True])
def test_local_ignored_repository_beside_visible_residue_is_held(board, tmp_path, bare):
    tid, ws = local_card(board)
    residue(ws)
    (ws / ".git" / "info" / "exclude").write_text(".venv/\n")
    inner = ws / ".venv" / "src" / "hidden"
    if bare:
        git(ws, "clone", "-q", "--bare", str(ws), str(inner))
        marker = inner / "HEAD"
    else:
        marker = nested_repo(ws, tmp_path, unpushed=True) / ".git"
    assert not ks._residue_only(ws)
    kb.complete_task(board, tid)
    survivor = kb.latest_run(board, tid).metadata.get("survivor") or {}
    assert survivor.get("kind") != "ref", survivor
    # Prism 324b848c219b: the patch excludes the ignored inner repo, so cleanup must not rmtree it
    assert marker.exists()
    assert not ks.remove_workspace_dir(board, tid, ws)
    assert marker.exists()
    held = board.execute("SELECT held_reason FROM task_workspace_survivors WHERE task_id=?", (tid,)).fetchone()
    assert held and "git checkout" in (held[0] or ""), held


@pytest.mark.parametrize("ignored", [False, True])
def test_remote_bare_repository_under_residue_is_held(db, tmp_path, ignored):
    ws = remote_ws(tmp_path)
    residue(ws)
    if ignored:
        (ws / ".git" / "info" / "exclude").write_text(".venv/\n")
    inner = ws / ".venv" / "bare.git"
    git(ws, "clone", "-q", "--bare", str(ws), str(inner))
    assert not _probe(db, ws)
    assert (inner / "HEAD").exists()


def test_probe_passes_a_carriage_return_in_plain_residue(db, tmp_path):
    ws = remote_ws(tmp_path)
    cache = ws / "parent\rdir" / "__pycache__"
    cache.mkdir(parents=True)
    (cache / "code.pyc").write_bytes(b"cache")
    assert _probe(db, ws)
    assert ws.exists()  # it answers, it removes nothing


def test_remote_carriage_return_in_residue_path_cannot_hide_repository(db, tmp_path):
    ws = remote_ws(tmp_path)
    inner = ws / "parent\rdir" / ".venv" / "checkout"
    make_repo(inner, tmp_path / "inner.git")
    (inner / "code.py").write_text("unpushed = 1\n")
    git(inner, "commit", "-qam", "unpushed")
    assert not _probe(db, ws)
    assert (inner / ".git").exists()


# ------------------------------------------------------------------ pins

def _literal(script, name):
    m = re.search(r"^%s=(\(.*?\))$" % name, script, re.M)
    assert m, name
    return ast.literal_eval(m.group(1))


def test_remote_proof_holds_a_local_path_remote(db, tmp_path, monkeypatch):
    """t_f47e4e3f: the SHIPPED proof (no widened G) holds a clean tree whose only remote is a local path, even with
    HEAD at that remote's exact tip: the path may share this clone's objects."""
    monkeypatch.setattr(ks, "_REMOTE_PROOF", _SHIPPED)
    ws = remote_ws(tmp_path)
    assert git(ws, "rev-parse", "HEAD") in git(ws, "ls-remote", "origin")
    assert not _probe(db, ws)
    assert (ws / "code.py").exists()


def test_remote_residue_list_matches_local():
    assert _literal(ks._REMOTE_PROOF, "R") == ks._RESIDUE_DIRS
    assert _literal(ks._REMOTE_PROOF, "F") == ks._RESIDUE_FILES
    assert set(ks._RESIDUE_DIRS) == {"__pycache__", ".pytest_cache", ".venv", "node_modules",
                                     ".mypy_cache", ".ruff_cache"}
    assert set(ks._RESIDUE_FILES) == {"*.pyc", ".coverage"}


def test_remote_proof_stays_small():
    # Shipped as one argv over ssh. The kernel cap is MAX_ARG_STRLEN (128 KiB per argv string); a 64 KB argv ran
    # on ace-media, ci-box and fleet-nas (t_f47e4e3f). 8 KB keeps the proof one screen a reviewer can read.
    assert len(ks._REMOTE_PROOF.encode()) < 8192


# ------------------------------------------------------------------ one walk per residue root (t_2bf18272)

def _plain_repo(tmp_path):
    ws = tmp_path / "walkws"
    ws.mkdir()
    git(ws, "init", "-q", "-b", "main")
    (ws / "code.py").write_text("value = 1\n")
    git(ws, "add", ".")
    git(ws, "-c", "user.name=T", "-c", "user.email=t@example.invalid", "commit", "-qm", "base")
    return ws


def _many_files(root, n):
    for i in range(n):
        d = root / f"pkg{i % 50}"
        d.mkdir(parents=True, exist_ok=True)
        (d / f"f{i}.js").write_text("1\n")


def _count_walks(monkeypatch):
    calls = []
    real = ks.os.walk

    def counting(top, *a, **kw):
        calls.append(Path(top))
        return real(top, *a, **kw)
    monkeypatch.setattr(ks.os, "walk", counting)
    return calls


def test_residue_scan_walks_each_root_once(tmp_path, monkeypatch):
    """A node_modules of 3,000 untracked files is listed file by file; the scan walks it once, not 3,000 times."""
    ws = _plain_repo(tmp_path)
    _many_files(ws / "node_modules", 3000)
    _many_files(ws / ".venv" / "lib", 20)
    ks._STATUS_CACHE.clear()
    assert len(ks._status_records(ws)) >= 3020  # one record per file: the quadratic case
    calls = _count_walks(monkeypatch)
    assert ks._residue_nested_repo(ws) is None
    assert sorted(calls) == sorted([ws / "node_modules", ws / ".venv"]), len(calls)
    calls.clear()
    assert ks._residue_only(ws)
    assert sorted(calls) == sorted([ws / "node_modules", ws / ".venv"]), len(calls)
    ks._STATUS_CACHE.clear()


def test_residue_memo_keys_keep_case(tmp_path, monkeypatch):
    """A Windows Path compares case-insensitively; the memo must not let `A/node_modules` (no repo)
    answer for `a/node_modules` (a repo) on a case-sensitive directory. Emulated with a case-folding
    Path, since this host's PosixPath is case-sensitive."""
    class _FoldPath(type(Path())):
        def __eq__(self, other):
            return str(self).casefold() == str(other).casefold()

        def __hash__(self):
            return hash(str(self).casefold())

    (tmp_path / "A" / "node_modules").mkdir(parents=True)
    (tmp_path / "A" / "node_modules" / "cache.js").write_text("1\n")
    private = tmp_path / "a" / "node_modules" / "private"
    private.mkdir(parents=True)
    git(private, "init", "-q")
    monkeypatch.setattr(ks, "Path", _FoldPath)
    seen = {}
    assert ks._holds_repo(tmp_path / "A" / "node_modules" / "cache.js", seen) is False
    assert ks._holds_repo(private, seen) is True
    assert len(seen) == 2


@pytest.mark.parametrize("kind", ["dir", "gitfile", "bare"])
def test_residue_scan_finds_a_deep_repository_among_many_files(tmp_path, kind):
    ws = _plain_repo(tmp_path)
    _many_files(ws / "node_modules", 500)
    deep = ws / "node_modules" / "pkg7" / "a" / "b" / "c"
    deep.mkdir(parents=True)
    if kind == "dir":
        git(deep, "init", "-q")
    elif kind == "gitfile":
        (deep / ".git").write_text("gitdir: /elsewhere\n")
    else:
        git(ws, "init", "-q", "--bare", str(deep / "x.git"))
    ks._STATUS_CACHE.clear()
    assert ks._residue_nested_repo(ws) is not None
    assert not ks._residue_only(ws)
    ks._STATUS_CACHE.clear()


def test_residue_scan_unreadable_directory_still_raises(tmp_path):
    ws = _plain_repo(tmp_path)
    _many_files(ws / "node_modules", 200)
    locked = ws / "node_modules" / "locked"
    locked.mkdir()
    (locked / "x.js").write_text("1\n")
    ks._STATUS_CACHE.clear()
    ks._status_records(ws)  # read status while readable, so the record list matches a real listing
    locked.chmod(0)
    try:
        if os.access(locked, os.R_OK):
            pytest.skip("running as root: chmod 0 does not deny reads")
        with pytest.raises(PermissionError):
            ks._residue_nested_repo(ws)
        with pytest.raises(PermissionError):
            ks._residue_only(ws)
    finally:
        locked.chmod(0o755)
        ks._STATUS_CACHE.clear()
