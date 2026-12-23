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

from tests.hermes_cli._survivor_gh_fake import proof_accepts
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


def test_local_residue_only_tree_is_deleted_at_completion(board):
    tid, ws = local_card(board)
    residue(ws)
    assert kb.complete_task(board, tid)
    assert not ws.exists()
    survivor = kb.latest_run(board, tid).metadata["survivor"]
    assert survivor["kind"] == "ref"  # residue is never preserved as a patch
    assert not kb.list_attachments(board, tid)


def test_local_residue_removed_by_the_deleter(board):
    tid, ws = local_card(board)
    residue(ws)
    assert ks.remove_workspace_dir(board, tid, ws)
    assert not ws.exists()
    assert not kb.list_attachments(board, tid)  # residue is rmtree'd, never preserved


def test_local_write_after_the_proof_holds_the_tree(board, monkeypatch):
    """Prism 1ad439690afa: a file written AFTER the proof (during the capture / push) but before rmtree is
    real work; the deleter re-reads status uncached right before the bytes go and holds."""
    tid, ws = local_card(board)
    residue(ws)
    real_push = ks.push_unpushed_survivor

    def late_write(conn, task_id, workspace):
        real_push(conn, task_id, workspace)
        (ws / "late.py").write_text("written after the proof\n")
    monkeypatch.setattr(ks, "push_unpushed_survivor", late_write)
    assert not ks.remove_workspace_dir(board, tid, ws)
    assert (ws / "late.py").exists()


def test_local_second_edit_of_already_dirty_file_after_the_proof_holds(board, monkeypatch):
    """Prism 1717131e9d0a: a tracked file that was ALREADY dirty keeps its ` M` status line when it is edited
    again after the proof, so a records-only comparison misses it; the lstat fingerprint (mtime_ns, size) of
    every status entry must catch the second edit."""
    tid, ws = local_card(board)
    (ws / "code.py").write_text("value = 2\n")          # dirty before the proof (captured as the patch)
    real_push = ks.push_unpushed_survivor

    def late_edit(conn, task_id, workspace):
        real_push(conn, task_id, workspace)
        (ws / "code.py").write_text("value = 3  # edited again after the proof\n")
    monkeypatch.setattr(ks, "push_unpushed_survivor", late_edit)
    assert not ks.remove_workspace_dir(board, tid, ws)
    assert (ws / "code.py").read_text().startswith("value = 3")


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


# ------------------------------------------------------------------ the same proof, run on this host (t_75cd16e1)

def _local_held(conn, tid):
    row = conn.execute("SELECT held_reason FROM task_workspace_survivors WHERE task_id=?", (tid,)).fetchone()
    return (row and row[0]) or ""


def _side(ws, *, push=False):
    git(ws, "checkout", "-q", "-b", "side")
    (ws / "code.py").write_text("side = 1\n")
    git(ws, "commit", "-qam", "side")
    if push:
        git(ws, "push", "-q", "origin", "side")
    git(ws, "checkout", "-q", "main")


@pytest.mark.parametrize("shape,why", [
    ("branch", "a branch, tag or stash has none"), ("stale_branch", "a branch, tag or stash has none"),
    ("tag", "a branch, tag or stash has none"), ("blob_tag", "a branch, tag or stash has none"),
    ("stash", "stashes"), ("rebase", "is in progress"), ("borrower", "another clone borrows objects"),
    ("worktree", "a linked worktree still uses"), ("ignored", "ignored or untracked work"),
    ("remote_gone", "HEAD durability unknown"), ("bare", "bare repository"),
    ("filter", "unsupported:config"), ("annotated_tag", "a branch, tag or stash has none"),
    ("merge", "is in progress"), ("derived_submodule", "unsupported:submodules"),
    ("uncaptured", "a repository the capture does not look at")])
def test_completion_keeps_what_the_capture_never_looked_at(board, tmp_path, monkeypatch, shape, why):
    """HEAD is pushed and the tree is clean, so `_capture` is satisfied; the rest was deleted unseen."""
    proof_accepts(monkeypatch, tmp_path)
    if shape in ("bare", "uncaptured"):
        # A card of loose directories: `_repos` finds neither a bare repository nor one under build output.
        tid = kb.create_task(board, title="loose fixture")
        ws = kbw.resolve_workspace(kb.get_task(board, tid))
        kbw.set_workspace_path(board, tid, ws)
    else:
        tid, ws = local_card(board)
    bare = tmp_path / f"{tid}.git"
    if shape in ("branch", "stale_branch", "tag", "remote_gone"):
        _side(ws, push=shape in ("stale_branch", "remote_gone"))
        if shape == "stale_branch":
            git(bare, "update-ref", "-d", "refs/heads/side")
            assert git(ws, "rev-parse", "origin/side")
        elif shape == "tag":
            git(ws, "tag", "keep", "side")
            git(ws, "branch", "-qD", "side")
        elif shape == "remote_gone":
            bare.rename(tmp_path / "moved.git")
    elif shape == "blob_tag":
        (tmp_path / "only").write_text("ONLY COPY\n")
        git(ws, "tag", "keep", git(ws, "hash-object", "-w", str(tmp_path / "only")))
    elif shape == "filter":
        git(ws, "config", "filter.x.clean", "cat")
    elif shape == "merge":  # only MERGE_HEAD names the other commit
        other = git(ws, "commit-tree", "HEAD^{tree}", "-p", "HEAD", "-m", "ONLY COPY")
        git(ws, "merge", "-q", "--no-ff", "--no-commit", other)
    elif shape == "derived_submodule":  # `git status` in the parent runs git in it, under its own config
        hook = tmp_path / "hook.sh"
        hook.write_text(f"#!/bin/sh\ntouch {tmp_path / 'ran'}\ncat\n")
        hook.chmod(0o755)
        sub = ws / "node_modules" / "sub"
        make_repo(sub, tmp_path / "sub.git")
        git(ws, "add", "node_modules/sub")
        git(ws, "commit", "-qm", "gitlink")
        git(ws, "push", "-q", "origin", "HEAD:main")
        (sub / ".git" / "info" / "attributes").write_text("* filter=x\n")
        git(sub, "config", "filter.x.clean", str(hook))
        os.utime(sub / "code.py", (1, 1))
        # The capture that precedes the removal reads this tree too, as it always did; only the removal is asked here.
        remove = ks.remove_workspace_dir
        monkeypatch.setattr(ks, "remove_workspace_dir",
                            lambda *a, **kw: ((tmp_path / "ran").unlink(), remove(*a, **kw))[1])
    elif shape == "annotated_tag":  # on the pushed HEAD: only the tag object is unpublished
        git(ws, "tag", "-a", "-m", "ONLY COPY", "keep")
    elif shape == "stash":
        (ws / "code.py").write_text("stashed = 1\n")
        git(ws, "stash", "-q")
    elif shape == "rebase":
        (ws / ".git" / "rebase-merge").mkdir()
    elif shape == "borrower":
        git(ws, "clone", "-q", "--shared", str(ws), str(ws.parent / "t_other"))
    elif shape == "worktree":
        git(ws, "worktree", "add", "-q", "--detach", str(tmp_path / "elsewhere"))
    elif shape == "ignored":
        (ws / ".git" / "info" / "exclude").write_text(".env\n")
        (ws / ".env").write_text("ONLY COPY\n")
    else:
        inner = ws / ("store" if shape == "bare" else "node_modules/pkg")
        make_repo(inner, tmp_path / "inner.git")
        if shape == "bare":
            for child in (inner / ".git").iterdir():
                child.rename(inner / child.name)
            (inner / ".git").rmdir()
        else:  # its own config names a program that `git status` starts: hold it without running git there
            hook = tmp_path / "hook.sh"
            hook.write_text(f"#!/bin/sh\ntouch {tmp_path / 'ran'}\n")
            hook.chmod(0o755)
            git(inner, "config", "core.fsmonitor", str(hook))
    assert kb.complete_task(board, tid, summary="done")
    assert not (tmp_path / "ran").exists()
    assert ws.is_dir() and any(ws.iterdir())
    assert why in _local_held(board, tid), _local_held(board, tid)


@pytest.mark.parametrize("shape", ["one_branch", "live_side_branch", "pushed_tag", "unpushed_head", "residue", "hooks"])
def test_completion_still_removes_a_tree_with_nothing_unsaved(board, tmp_path, monkeypatch, shape):
    proof_accepts(monkeypatch, tmp_path)
    tid, ws = local_card(board)
    if shape != "one_branch":
        _side(ws, push=True)
    if shape == "pushed_tag":
        git(ws, "tag", "-a", "-m", "published", "keep")
        git(ws, "push", "-q", "origin", "keep")
    elif shape == "unpushed_head":  # saved as a patch, as before
        git(ws, "checkout", "-q", "-b", "work")
        _commit(ws)
        (ws / "new.py").write_text("untracked = 1\n")
    elif shape == "residue":
        residue(ws)
    elif shape == "hooks":  # switched off in the capture and in the proof
        hook = tmp_path / "hook.sh"
        hook.write_text(f"#!/bin/sh\ntouch {tmp_path / 'ran'}\n")
        hook.chmod(0o755)
        shutil.copy(hook, ws / ".git" / "hooks" / "post-index-change")
        os.utime(ws / "code.py", (1, 1))
        git(ws, "config", "core.fsmonitor", str(hook))
    assert kb.complete_task(board, tid)
    assert not (tmp_path / "ran").exists()
    assert not ws.exists(), _local_held(board, tid)
    patches = [a.filename for a in kb.list_attachments(board, tid) if a.filename.endswith(".patch")]
    assert bool(patches) is (shape == "unpushed_head")


@pytest.mark.parametrize("late", ["commit", "branch", "repository", "ignored", "edit"])
def test_completion_rereads_the_tree_after_the_proof(board, tmp_path, monkeypatch, late):
    """Whatever lands while the proof waits on the network is seen by the last local read."""
    proof_accepts(monkeypatch, tmp_path)
    tid, ws = local_card(board)
    (ws / ".git" / "info" / "exclude").write_text(".env\n")
    real = ks.prove_local

    def prove(*a):
        real(*a)
        if a[1] != "saved":
            return
        if late == "commit":
            _commit(ws)
        elif late == "branch":
            git(ws, "branch", "late", git(ws, "commit-tree", "HEAD^{tree}", "-m", "ONLY COPY"))
        elif late == "repository":
            make_repo(ws / "late", tmp_path / "late.git")
        else:
            (ws / (".env" if late == "ignored" else "code.py")).write_text("ONLY COPY\n")
    monkeypatch.setattr(ks, "prove_local", prove)
    assert kb.complete_task(board, tid, summary="done")
    assert ws.is_dir() and "changed after its proof" in _local_held(board, tid), _local_held(board, tid)


def _ask(db, ws, side):
    """The proof's verdict on ``ws`` ('' = may go), run as the pool host or as this host runs it."""
    if side == "pool":
        return "" if ks.remove_workspace_dir(db, "t_11111111", ws, remote_host=HOST) else _held(db)
    try:
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(kbw, "_managed_scratch_roots", lambda *_: [])  # this fixture has no board root
            mp.setattr(ks.subprocess, "run", _RUN)
            ks.prove_local(ws, "dirt", [ws])
    except ks.SurvivorUnavailable as exc:
        return str(exc)
    return ""


@pytest.mark.parametrize("side", ["pool", "studio"])
@pytest.mark.parametrize("late", ["branch", "tag", "stash"])
def test_a_ref_made_during_the_network_calls_holds(db, tmp_path, monkeypatch, side, late):
    ws = remote_ws(tmp_path)
    cmd = {"branch": "'branch','late'", "tag": "'tag','late'", "stash": "'update-ref','refs/stash','HEAD'"}[late]
    anchor = " seen.clear()\n"
    assert ks._REMOTE_PROOF.count(anchor) == 1
    monkeypatch.setattr(ks, "_REMOTE_PROOF", ks._REMOTE_PROOF.replace(anchor, f"{anchor} git(p,{cmd})\n"))
    assert "the tree changed during this proof" in _ask(db, ws, side) and ws.is_dir()


@pytest.mark.parametrize("side", ["pool", "studio"])
@pytest.mark.parametrize("via", ["fsmonitor", "hook", "filter", "include", "worktree_config", "sshcommand", "commondir",
                                 "submodule"])
def test_the_proof_runs_no_program_of_the_tree(db, tmp_path, side, via):
    """Prism 531934c54477: a tree's own git settings can name a program; the proof ran it. Pool hosts too."""
    ws = remote_ws(tmp_path)
    ran, hook = tmp_path / "ran", tmp_path / "hook.sh"
    hook.write_text(f"#!/bin/sh\ntouch {ran}\ncat\n")
    hook.chmod(0o755)
    if via == "fsmonitor":
        git(ws, "config", "core.fsmonitor", str(hook))
    elif via == "hook":
        for name in ("post-index-change", "reference-transaction", "pre-auto-gc"):
            shutil.copy(hook, ws / ".git" / "hooks" / name)
        os.utime(ws / "code.py", (1, 1))  # status refreshes the index
    elif via == "filter":
        (ws / ".git" / "info" / "attributes").write_text("* filter=x\n")
        git(ws, "config", "filter.x.clean", str(hook))
        os.utime(ws / "code.py", (1, 1))
    elif via == "include":
        (tmp_path / "inc").write_text(f"[core]\n\tfsmonitor = {hook}\n")
        git(ws, "config", "include.path", str(tmp_path / "inc"))
    elif via == "worktree_config":
        (ws / ".git" / "info" / "attributes").write_text("* filter=x\n")
        git(ws, "config", "extensions.worktreeConfig", "true")
        git(ws, "config", "--worktree", "filter.x.clean", str(hook))
        os.utime(ws / "code.py", (1, 1))
    elif via == "sshcommand":
        git(ws, "config", "core.sshCommand", str(hook))
        git(ws, "config", "remote.origin.url", "git@github.com:no/such.git")
    elif via == "commondir":
        make_repo(tmp_path / "other", tmp_path / "other.git")
        git(tmp_path / "other", "config", "core.fsmonitor", str(hook))
        (ws / ".git" / "commondir").write_text(str(tmp_path / "other" / ".git"))
    else:
        make_repo(ws / "sub", tmp_path / "sub.git")
        git(ws, "add", "sub")
        git(ws, "commit", "-qm", "gitlink")
        git(ws, "push", "-q", "origin", "main")
        git(ws / "sub", "config", "core.fsmonitor", str(hook))
    ran.unlink(missing_ok=True)
    held = _ask(db, ws, side)
    assert not ran.exists(), held
    if via in ("fsmonitor", "hook"):  # switched off, so the clean tree may go
        assert not held and ws.exists() is (side == "studio")
    else:
        assert "unsupported:" + ("submodules" if via == "submodule" else "config") in held and ws.is_dir()


def test_completion_keeps_the_tree_when_the_proof_gives_no_answer(board, monkeypatch):
    """...and that hold is not final: the next cleanup asks again."""
    tid, ws = local_card(board)
    real = subprocess.run

    def slow(argv, **kw):
        if argv[0] == sys.executable:
            raise subprocess.TimeoutExpired(argv, 60)
        return real(argv, **kw)
    monkeypatch.setattr(ks.subprocess, "run", slow)
    assert not ks.remove_workspace_dir(board, tid, ws)
    assert (ws / "code.py").exists() and "did not finish" in _local_held(board, tid)
    monkeypatch.setattr(ks.subprocess, "run", real)
    assert ks.remove_workspace_dir(board, tid, ws)


# ------------------------------------------------------------------ remote proof (python -c over ssh)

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
    # The lender scan's second root is a real directory on fleet hosts; point it into tmp_path.
    scratch = "Path('/srv/ci/scratch')"
    assert ks._REMOTE_PROOF.count(scratch) == 1
    monkeypatch.setattr(ks, "_REMOTE_PROOF", ks._REMOTE_PROOF.replace(g, g + repr(str(tmp_path) + "/") + ",")
                        .replace(scratch, f"Path({str(tmp_path / 'ci-scratch')!r})"))
    yield c
    c.close()


HOST = SimpleNamespace(name="fixture", target="unused", ssh_port=22)


def remote_ws(tmp_path):
    ws = tmp_path / "ws"
    make_repo(ws, tmp_path / "origin.git")
    return ws


def test_remote_residue_only_tree_is_deleted(db, tmp_path):
    ws = remote_ws(tmp_path)
    residue(ws)
    (ws / ".gitignore").write_text("node_modules/\n")  # ignored residue (!!) also counts
    git(ws, "add", ".gitignore")
    git(ws, "commit", "-qm", "ignore")
    git(ws, "push", "-q", "origin", "HEAD:main")
    (ws / "node_modules" / "x").mkdir(parents=True)
    (ws / "node_modules" / "x" / "index.js").write_text("1\n")
    assert ks.remove_workspace_dir(db, "t_11111111", ws, remote_host=HOST)
    assert not ws.exists()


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
    assert not ks.remove_workspace_dir(db, "t_11111111", ws, remote_host=HOST)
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
    assert not ks.remove_workspace_dir(db, "t_11111111", ws, remote_host=HOST)
    assert (ws / "code.py").exists()
    held = db.execute("SELECT held_reason FROM task_workspace_survivors").fetchone()[0]
    assert why in held, held


def test_remote_clean_side_refs_and_gone_worktree_are_deleted(db, tmp_path):
    """Control for the keep rule: live side branch, tag, pruned worktree and a reflog-only commit do not hold."""
    ws = remote_ws(tmp_path)
    _commit(ws)
    git(ws, "reset", "-q", "--hard", "HEAD~1")
    git(ws, "checkout", "-q", "-b", "side")
    git(ws, "commit", "-q", "--allow-empty", "-m", "side")
    git(ws, "push", "-q", "origin", "side")
    git(ws, "tag", "local-tag", "side")
    git(ws, "tag", "-a", "-m", "x", "pushed-tag", "side")
    git(ws, "push", "-q", "origin", "pushed-tag")
    git(ws, "checkout", "-q", "main")
    git(ws, "worktree", "add", "-q", "--detach", str(tmp_path / "elsewhere"))
    shutil.rmtree(tmp_path / "elsewhere")
    assert ks.remove_workspace_dir(db, "t_11111111", ws, remote_host=HOST)
    assert not ws.exists()


def test_remote_live_process_in_the_tree_holds(db, tmp_path, monkeypatch):
    """t_343105f1: a clean pushed tree a process still works in is kept; so is one whose check cannot run."""
    ws = remote_ws(tmp_path)
    (ws / "__pycache__").mkdir()
    proc = subprocess.Popen(["sleep", "60"], cwd=ws / "__pycache__")
    try:
        assert not ks.remove_workspace_dir(db, "t_11111111", ws, remote_host=HOST)
    finally:
        proc.kill()
        proc.wait()
    assert (ws / "code.py").exists()
    shipped = ks._REMOTE_PROOF
    broken = shipped.replace("'/proc/self'", "'/nonexistent'").replace("'lsof'", "'no-such-lsof'")
    assert broken != shipped
    monkeypatch.setattr(ks, "_REMOTE_PROOF", broken)
    assert not ks.remove_workspace_dir(db, "t_11111111", ws, remote_host=HOST)
    monkeypatch.setattr(ks, "_REMOTE_PROOF", shipped)
    assert ks.remove_workspace_dir(db, "t_11111111", ws, remote_host=HOST)


def _held(db):
    return db.execute("SELECT held_reason FROM task_workspace_survivors").fetchone()[0]


def test_remote_no_readable_cwd_holds(db, tmp_path, monkeypatch):
    """t_e115e535: /proc is there but no process's cwd could be read: the live-process check saw nothing, keep."""
    ws = remote_ws(tmp_path)
    shipped = ks._REMOTE_PROOF
    blind = shipped.replace("'/proc/self'", repr(str(tmp_path))).replace("os.listdir('/proc')", "['self']")
    assert blind.count("['self']") == 1 and repr(str(tmp_path)) in blind
    monkeypatch.setattr(ks, "_REMOTE_PROOF", blind)
    assert not ks.remove_workspace_dir(db, "t_11111111", ws, remote_host=HOST)
    assert (ws / "code.py").exists() and "live process check failed" in _held(db)
    monkeypatch.setattr(ks, "_REMOTE_PROOF", shipped)
    assert ks.remove_workspace_dir(db, "t_11111111", ws, remote_host=HOST)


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
    assert not ks.remove_workspace_dir(db, "t_11111111", ws, remote_host=HOST)
    assert (ws / "code.py").exists() and "is in progress" in _held(db)


def test_remote_core_worktree_elsewhere_holds(db, tmp_path):
    """t_e115e535: with core.worktree elsewhere, `git status` never sees the loose files in this tree."""
    ws, other = remote_ws(tmp_path), tmp_path / "elsewhere"
    other.mkdir()
    shutil.copy(ws / "code.py", other / "code.py")
    (ws / "only.txt").write_text("ONLY COPY\n")
    git(ws, "config", "core.worktree", str(other))
    assert git(ws, "status", "--porcelain") == ""
    assert not ks.remove_workspace_dir(db, "t_11111111", ws, remote_host=HOST)
    assert (ws / "only.txt").exists() and "unsupported:core_worktree" in _held(db)
    (ws / "only.txt").unlink()
    git(ws, "config", "core.worktree", str(ws))  # control: names this very tree
    assert ks.remove_workspace_dir(db, "t_11111111", ws, remote_host=HOST)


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
    assert not ks.remove_workspace_dir(db, "t_11111111", ws, remote_host=HOST)
    assert (ws / "code.py").exists() and "a branch, tag or stash has none" in _held(db)
    git(ws, "push", "-q", "two", f"refs/tags/{name}")  # control: any one remote advertising it is enough
    assert ks.remove_workspace_dir(db, "t_11111111", ws, remote_host=HOST)


@pytest.mark.parametrize("where", ["t_2/repo", "t_2", "ci-scratch/t_2/repo", "relative", "bare", "separate", "linked", "quoted"])
def test_remote_lender_is_kept_while_a_borrower_exists(db, tmp_path, where):
    """t_e115e535: a `--shared` clone reads this tree's objects; nothing in the lender itself records that."""
    ws, bare = tmp_path / "boards" / "default" / "t_11111111", tmp_path / "origin.git"
    make_repo(ws, bare)
    near = ws.parent / "t_2" / "repo"
    borrower = {"t_2/repo": near, "t_2": near.parent, "relative": near, "bare": near, "separate": near,
                "quoted": near,
                "linked": tmp_path / "far"}.get(where, tmp_path / where)
    borrower.parent.mkdir(parents=True, exist_ok=True)
    out = tmp_path / "out.git"  # Prism d4450c00bea9: the checkout is in the scanned place, its git directory is not
    git(ws, "clone", "-q", "--shared", *{"bare": ["--bare"], "separate": [f"--separate-git-dir={out}"]}.get(where, []),
        str(ws), str(borrower))
    link = {"bare": borrower, "separate": out}.get(where, borrower / ".git") / "objects" / "info" / "alternates"
    if where == "linked":
        near.parent.mkdir()
        git(borrower, "worktree", "add", "-q", "--detach", str(near))
    if where == "relative":
        link.write_text(os.path.relpath(ws / ".git" / "objects", link.parents[1]) + "\n")
    if where == "quoted":  # Prism fd8311bbbae7: git decodes C-style escapes in a quoted line
        link.write_text('"' + "".join(f"\\{b:03o}" for b in os.fsencode(ws / ".git" / "objects")) + '"\n')
    assert git(borrower, "cat-file", "-t", "HEAD") == "commit"
    assert not ks.remove_workspace_dir(db, "t_11111111", ws, remote_host=HOST)
    assert (ws / "code.py").exists() and "another clone borrows objects" in _held(db)
    link.write_text(str(ws) + "-other/.git/objects\n")  # control: a neighbour with a longer name is not this tree
    assert ks.remove_workspace_dir(db, "t_11111111", ws, remote_host=HOST)
    assert not ws.exists()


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
    assert not ks.remove_workspace_dir(db, "t_11111111", ws, remote_host=HOST)
    assert (ws / "code.py").read_text() == "hidden = 1\n"


def test_remote_dot_git_symlink_holds(db, tmp_path):
    """Prism 93928f6bdfed: a `.git` that is a symlink (a redirected or half-registered worktree) is not a
    plain dir; `.exists()` on a dangling link is False and the old proof treated the tree as a non-repo."""
    ws = remote_ws(tmp_path)
    real = ws / ".git"
    moved = tmp_path / "moved-gitdir"
    real.rename(moved)
    real.symlink_to(moved)
    assert not ks.remove_workspace_dir(db, "t_11111111", ws, remote_host=HOST)
    assert ws.exists() and (ws / "code.py").exists()
    moved.rename(tmp_path / "gone-gitdir")          # now dangling: still not a deletable tree
    assert not ks.remove_workspace_dir(db, "t_11111111", ws, remote_host=HOST)
    assert ws.exists()


def test_remote_mutation_without_residue_branch_holds(db, tmp_path, monkeypatch):
    """Mutation: the remote proof with its residue test removed holds the residue fixture again."""
    script = ks._REMOTE_PROOF
    mutant = script.replace("r[:2] in('??','!!') and res(r[3:])", "False")
    assert mutant != script
    monkeypatch.setattr(ks, "_REMOTE_PROOF", mutant)
    ws = remote_ws(tmp_path)
    residue(ws)
    assert not ks.remove_workspace_dir(db, "t_11111111", ws, remote_host=HOST)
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


def test_local_residue_without_nested_repo_is_still_deleted(board):
    tid, ws = local_card(board)
    residue(ws)
    (ws / ".venv" / "src" / "vendored").mkdir(parents=True)
    (ws / ".venv" / "src" / "vendored" / "code.py").write_text("plain file, no .git\n")
    assert ks._residue_only(ws)
    assert ks.remove_workspace_dir(board, tid, ws)
    assert not ws.exists()


@pytest.mark.parametrize("ignored", [False, True])
def test_remote_residue_dir_holding_a_nested_repo_is_held(db, tmp_path, ignored):
    ws = remote_ws(tmp_path)
    residue(ws)
    if ignored:  # `!! .venv/` is reported collapsed; the walk must still find the nested .git
        (ws / ".git" / "info" / "exclude").write_text(".venv/\n")
    inner = nested_repo(ws, tmp_path, unpushed=True)
    assert not ks.remove_workspace_dir(db, "t_11111111", ws, remote_host=HOST)
    assert (inner / ".git").exists()


def test_remote_residue_without_nested_repo_is_deleted(db, tmp_path):
    ws = remote_ws(tmp_path)
    residue(ws)
    (ws / ".git" / "info" / "exclude").write_text(".venv/\n")
    (ws / ".venv" / "src" / "vendored").mkdir(parents=True)
    (ws / ".venv" / "src" / "vendored" / "code.py").write_text("plain file, no .git\n")
    assert ks.remove_workspace_dir(db, "t_11111111", ws, remote_host=HOST)
    assert not ws.exists()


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
    assert held and "nested repository" in (held[0] or ""), held


@pytest.mark.parametrize("ignored", [False, True])
def test_remote_bare_repository_under_residue_is_held(db, tmp_path, ignored):
    ws = remote_ws(tmp_path)
    residue(ws)
    if ignored:
        (ws / ".git" / "info" / "exclude").write_text(".venv/\n")
    inner = ws / ".venv" / "bare.git"
    git(ws, "clone", "-q", "--bare", str(ws), str(inner))
    assert not ks.remove_workspace_dir(db, "t_11111111", ws, remote_host=HOST)
    assert (inner / "HEAD").exists()


def test_remote_carriage_return_in_plain_residue_is_deleted(db, tmp_path):
    ws = remote_ws(tmp_path)
    cache = ws / "parent\rdir" / "__pycache__"
    cache.mkdir(parents=True)
    (cache / "code.pyc").write_bytes(b"cache")
    assert ks.remove_workspace_dir(db, "t_11111111", ws, remote_host=HOST)
    assert not ws.exists()


def test_remote_carriage_return_in_residue_path_cannot_hide_repository(db, tmp_path):
    ws = remote_ws(tmp_path)
    inner = ws / "parent\rdir" / ".venv" / "checkout"
    make_repo(inner, tmp_path / "inner.git")
    (inner / "code.py").write_text("unpushed = 1\n")
    git(inner, "commit", "-qam", "unpushed")
    assert not ks.remove_workspace_dir(db, "t_11111111", ws, remote_host=HOST)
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
    assert not ks.remove_workspace_dir(db, "t_11111111", ws, remote_host=HOST)
    assert (ws / "code.py").exists()


def test_remote_residue_list_matches_local():
    assert _literal(ks._REMOTE_PROOF, "R") == ks._RESIDUE_DIRS
    assert _literal(ks._REMOTE_PROOF, "F") == ks._RESIDUE_FILES
    assert set(ks._RESIDUE_DIRS) == {"__pycache__", ".pytest_cache", ".venv", "node_modules",
                                     ".mypy_cache", ".ruff_cache"}
    assert set(ks._RESIDUE_FILES) == {"*.pyc", ".coverage"}


def test_remote_proof_stays_small():
    # Shipped as one argv over ssh. The kernel cap is MAX_ARG_STRLEN (128 KiB per argv string); a 64 KB argv ran
    # on ace-media, ci-box and fleet-nas (t_f47e4e3f). 9 KB keeps the proof readable in one sitting.
    assert len(ks._REMOTE_PROOF.encode()) < 9216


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
