"""Tests for workspace + project-root resolution."""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

from agent.lsp.workspace import (
    clear_cache,
    find_git_worktree,
    is_inside_workspace,
    nearest_root,
    normalize_path,
    resolve_workspace_for_file,
)


@pytest.fixture(autouse=True)
def _clear():
    clear_cache()
    yield
    clear_cache()


def test_shared_scratch_is_not_a_project_but_its_checkouts_are(tmp_path, monkeypatch):
    home = tmp_path / "profile"
    monkeypatch.setenv("HERMES_HOME", str(home))
    scratch = home / "cache" / "scratch"
    (scratch / ".git").mkdir(parents=True)
    task = scratch / "task"
    task.mkdir()
    target = task / "probe.py"
    target.touch()
    assert resolve_workspace_for_file(str(target), cwd=str(scratch)) == (None, False)
    # The same running session may initialize the project after editing the file.
    (task / ".git").mkdir()
    assert resolve_workspace_for_file(str(target), cwd=str(scratch)) == (str(task), True)


def test_other_profiles_scratch_is_not_a_workspace(tmp_path, monkeypatch):
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    alpha = tmp_path / "profiles" / "alpha"
    scratch = alpha / "cache" / "scratch"
    (scratch / ".git").mkdir(parents=True)
    target = scratch / "edit.py"
    target.touch()
    for active in (alpha, tmp_path / "profiles" / "beta", alpha):
        token = set_hermes_home_override(active)
        try:
            assert resolve_workspace_for_file(str(target), cwd=str(scratch)) == (None, False)
        finally:
            reset_hermes_home_override(token)


@pytest.mark.platforms("posix")
def test_relocated_sibling_scratch_tracks_new_profiles_and_retargeting(tmp_path, monkeypatch):
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    profiles = tmp_path / "profiles"
    beta = profiles / "beta"
    beta.mkdir(parents=True)
    token = set_hermes_home_override(beta)
    try:
        alpha = profiles / "alpha"
        staged = profiles / ".staged"
        (staged / "cache").mkdir(parents=True)
        link = alpha / "cache" / "scratch"
        for name in ("one", "two"):
            root = tmp_path / name
            (root / ".git").mkdir(parents=True)
            file = root / "edit.py"
            file.touch()
            assert resolve_workspace_for_file(str(file), cwd=str(root)) == (str(root), True)
            if name == "one":
                # A rename can change membership without changing the entry
                # count or advancing a coarse filesystem clock.
                staged.rename(alpha)
            link.unlink(missing_ok=True)
            link.symlink_to(root, target_is_directory=True)
            assert resolve_workspace_for_file(str(file), cwd=str(root)) == (None, False)
            repo = root / "repo"
            (repo / ".git").mkdir(parents=True)
            assert resolve_workspace_for_file(str(repo), cwd=str(root)) == (str(repo), True)
    finally:
        reset_hermes_home_override(token)


def test_find_git_worktree_finds_dotgit(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".git").mkdir()
    sub = repo / "src" / "deep"
    sub.mkdir(parents=True)
    assert find_git_worktree(str(sub)) == str(repo)


def test_find_git_worktree_stops_at_tripwire_gitfile(tmp_path: Path):
    # kanban/workspaces/.git is a tripwire gitfile pointing nowhere. It must
    # NOT become an LSP root (pyright indexed every workspace -> V8-OOM),
    # and the walk must not continue up into the enclosing real repo.
    (tmp_path / ".git").mkdir()  # enclosing real repo (~/.hermes)
    ws = tmp_path / "workspaces"
    (ws / "t_x").mkdir(parents=True)
    (ws / ".git").write_text("gitdir: /nonexistent/kanban-scratch-workspace-is-not-a-repo\n")
    assert find_git_worktree(str(ws / "t_x")) is None
    # A real clone inside a scratch workspace still resolves to itself.
    clone = ws / "t_x" / "repo"
    (clone / ".git").mkdir(parents=True)
    assert find_git_worktree(str(clone)) == str(clone)


def test_find_git_worktree_accepts_live_worktree_gitfile(tmp_path: Path):
    gitdir = tmp_path / "main" / ".git" / "worktrees" / "wt"
    gitdir.mkdir(parents=True)
    wt = tmp_path / "wt"
    wt.mkdir()
    (wt / ".git").write_text(f"gitdir: {gitdir}\n")
    assert find_git_worktree(str(wt)) == str(wt)


def test_nearest_root_skips_package_dirs(tmp_path: Path):
    # hermes_cli/setup.py is a module inside a package, not a project
    # marker; treating it as one spawned a second pyright per worktree.
    root = tmp_path / "p"
    pkg = root / "hermes_cli"
    pkg.mkdir(parents=True)
    (root / "pyproject.toml").write_text("", encoding="utf-8")
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "setup.py").write_text("", encoding="utf-8")
    found = nearest_root(str(pkg / "main.py"), ["pyproject.toml", "setup.py"])
    assert found == str(root)


def test_resolve_workspace_for_file_uses_cwd_first(tmp_path: Path, monkeypatch):
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    file_path = repo / "x.py"
    file_path.write_text("", encoding="utf-8")
    # cwd is inside the repo
    monkeypatch.chdir(str(repo))
    root, gated = resolve_workspace_for_file(str(file_path))
    assert root == str(repo)
    assert gated is True


def test_resolve_workspace_for_file_survives_deleted_cwd(tmp_path: Path, monkeypatch):
    """A removed process cwd must read as "no anchor", not raise — the LSP
    workspace resolver runs inside a write tool and must never break a write
    that already landed on disk."""
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    file_path = repo / "x.py"
    file_path.write_text("")
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.chdir(scratch)
    scratch.rmdir()
    with pytest.raises(OSError):
        os.getcwd()

    root, gated = resolve_workspace_for_file(str(file_path))

    assert root == str(repo)
    assert gated is True
    # The diagnostics path logs through eventlog; its cwd-relative shortener must
    # not raise either, or the write succeeds with diagnostics silently dropped.
    from agent.lsp.eventlog import _short_path

    assert _short_path(str(file_path)) == str(file_path)


@pytest.mark.platforms("linux")
def test_normalize_path_expands_tilde(monkeypatch):
    # expanduser keys off USERPROFILE on native Windows, HOME elsewhere —
    # set the var the running host actually consults (host-native rule:
    # never fake the platform).
    if sys.platform == "win32":
        monkeypatch.setenv("USERPROFILE", r"C:\Users\fakeuser")
        expected_base = r"C:\Users\fakeuser"
    else:
        monkeypatch.setenv("HOME", "/home/user")
        expected_base = "/home/user"
    p = normalize_path("~/x.py")
    assert p == os.path.abspath(os.path.join(expected_base, "x.py"))


def test_find_git_worktree_cache_is_capped(tmp_path: Path, monkeypatch):
    """The start-dir cache resets past _WORKSPACE_CACHE_CAP instead of growing per distinct dir touched."""
    import agent.lsp.workspace as ws

    monkeypatch.setattr(ws, "_WORKSPACE_CACHE_CAP", 4)
    for i in range(6):
        d = tmp_path / f"d{i}"
        d.mkdir()
        assert find_git_worktree(str(d)) is None
    assert len(ws._workspace_cache) <= 4


@pytest.mark.platforms("posix")
def test_home_dotfiles_repo_never_roots_pyright_over_home(tmp_path: Path, monkeypatch):
    """$HOME itself is a git repo (the Studio's ~/.git, 2026-11-10) and a session runs with cwd=$HOME.
    A file under ~/.hermes must root pyright at ~/.hermes, whose pyrightconfig.json carries the scoped
    include list; a file with no project under $HOME must not root a server at $HOME at all, where no
    scope file exists and pyright would index the whole home (V8-OOM loop, t_9cba3363)."""
    import json

    from agent.lsp.servers import find_server_for_file

    home = tmp_path / "home"
    (home / ".git").mkdir(parents=True)
    hermes = home / ".hermes"
    (hermes / ".git").mkdir(parents=True)
    (hermes / "scripts").mkdir()
    scoped = {"include": ["scripts", "tests"], "exclude": ["kanban", "**/.git"]}
    (hermes / "pyrightconfig.json").write_text(json.dumps(scoped), encoding="utf-8")
    in_hermes = hermes / "scripts" / "tool.py"
    in_hermes.write_text("", encoding="utf-8")
    loose = home / "notes" / "scratch.py"
    loose.parent.mkdir()
    loose.write_text("", encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.chdir(home)

    ws, gated = resolve_workspace_for_file(str(in_hermes))
    assert gated is True
    pyright = find_server_for_file(str(in_hermes))
    assert pyright is not None and pyright.server_id == "pyright"
    root = pyright.resolve_root(str(in_hermes), ws)
    assert root == str(hermes)
    config = json.loads((Path(root) / "pyrightconfig.json").read_text(encoding="utf-8"))
    assert config["include"] == scoped["include"]

    assert resolve_workspace_for_file(str(loose)) == (None, False)
