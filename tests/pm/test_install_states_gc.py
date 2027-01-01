"""Dependency state of a deleted checkout is reclaimed; state anything live could still read, or
whose checkout this process merely cannot see, is kept (``pm/install_states.py``)."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pm.environments
import pytest
from hermes_cli.worktree_ops import _prune_stale_worktrees
from pm.filesystem import lock_fd
from pm.install_states import collect_orphan_install_states, orphan_install_states
from pm.store import tree_digest


def _state(installs, key, project_root):
    state = installs / key
    (state / "inputs").mkdir(parents=True)
    (state / "inputs" / ".project-root").write_text(str(project_root), encoding="utf-8")
    (state / "environments" / "gen" / "venv").mkdir(parents=True)
    return state


def test_startup_prune_reclaims_only_provably_deleted_checkouts(tmp_path, monkeypatch):
    installs = tmp_path / "home" / "installs"
    repo = tmp_path / "repo"
    (repo / ".worktrees").mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    live_root = tmp_path / "home" / "hermes-agent"
    live_root.mkdir(parents=True)
    live = _state(installs, "aaaa", live_root)
    gone_scratch = _state(installs, "bbbb", tmp_path / "home" / "cache" / "scratch" / "clone")
    gone_worktree = _state(installs, "cccc", repo / ".worktrees" / "removed-by-hand")
    # Pre-record state (no .project-root) has no evidence either way: never touched.
    unknown = installs / "dddd"
    (unknown / "environments").mkdir(parents=True)
    # A data root shared across a mount boundary records checkouts this process cannot see:
    # a host install from inside a container, a container install from the host.
    host_install = _state(installs, "eeee", tmp_path / "other-host-home" / ".hermes" / "hermes-agent")
    container_install = _state(installs, "ffff", tmp_path / "opt-hermes")

    assert orphan_install_states(installs) == [gone_scratch, gone_worktree]
    monkeypatch.setattr(pm.environments, "installs_root", lambda: installs)
    # No tree under .worktrees/ is old enough to prune: the reclaim must still run.
    _prune_stale_worktrees(str(repo))
    assert not gone_scratch.exists() and not gone_worktree.exists()
    assert all(p.is_dir() for p in (live, unknown, host_install, container_install))


def test_held_orphan_is_kept(tmp_path):
    installs = tmp_path / "installs"
    locked = _state(installs, "dddd", tmp_path / "gone-a")
    leased = _state(installs, "eeee", tmp_path / "gone-b")
    runtime = _state(installs, "ffff", tmp_path / "gone-c")

    fds = [os.open(locked / ".install.lock", os.O_CREAT | os.O_RDWR, 0o600)]
    for lease_dir in (leased / "environments" / "gen" / ".leases",
                      runtime / "pm-runtime" / "generations" / "gen" / ".leases"):
        lease_dir.mkdir(parents=True)
        fds.append(os.open(lease_dir / "reader", os.O_CREAT | os.O_RDWR, 0o600))
    assert all(lock_fd(fd, wait=False) for fd in fds)
    try:
        assert collect_orphan_install_states(installs) == []
        assert locked.is_dir() and leased.is_dir() and runtime.is_dir()
    finally:
        for fd in fds:
            os.close(fd)
    # Locks released (owner exited): all are reclaimed on the next pass.
    assert sorted(p.name for p in collect_orphan_install_states(installs)) == ["dddd", "eeee", "ffff"]


@pytest.mark.platforms("posix")
@pytest.mark.skipif(getattr(os, "geteuid", lambda: 1)() == 0, reason="root ignores directory modes")
def test_partly_removed_orphan_keeps_its_record_until_retried(tmp_path):
    installs = tmp_path / "installs"
    state = _state(installs, "aaaa", tmp_path / "gone")
    stuck = state / "environments" / "gen" / "venv"
    (stuck / "pyvenv.cfg").write_text("", encoding="utf-8")
    stuck.chmod(0o500)  # its entries cannot be unlinked: the removal stops part-way
    try:
        assert collect_orphan_install_states(installs) == []
        assert orphan_install_states(installs) == [state]
    finally:
        stuck.chmod(0o700)
    assert collect_orphan_install_states(installs) == [state] and not state.exists()


def test_unprovable_missing_checkout_is_reclaimed_once_unused_past_retention(tmp_path):
    (tmp_path / "home").mkdir()
    (tmp_path / "home" / "config.yaml").write_text("worktrees:\n  install_state_retention_days: 14\n", encoding="utf-8")
    installs = tmp_path / "home" / "installs"
    present_root = tmp_path / "review" / "present"
    present_root.mkdir(parents=True)
    fresh = _state(installs, "aaaa", tmp_path / "review" / "fresh")
    idle = _state(installs, "bbbb", tmp_path / "review" / "idle")
    leased = _state(installs, "cccc", tmp_path / "review" / "leased")
    present = _state(installs, "dddd", present_root)
    lease_dir = leased / "environments" / "gen" / ".leases"
    lease_dir.mkdir()
    fd = os.open(lease_dir / "reader", os.O_CREAT | os.O_RDWR, 0o600)
    assert lock_fd(fd, wait=False)
    month_ago = time.time() - 30 * 86400
    for state in (idle, leased, present):
        for path in sorted(state.rglob("*"), reverse=True) + [state]:
            os.utime(path, (month_ago, month_ago), follow_symlinks=False)
    try:
        assert collect_orphan_install_states(installs) == [idle]
    finally:
        os.close(fd)
    assert all(p.is_dir() for p in (fresh, leased, present)) and not idle.exists()


@pytest.mark.parametrize(("days", "reclaimed"), [(0, False), (1, True), (None, False)])
def test_retention_days_from_config_yaml_decides_reclaim(tmp_path, days, reclaimed):
    """0 keeps an unprovable state forever; a custom value moves the cutoff (2 days idle: kept
    under the 14-day default, reclaimed under 1)."""
    if days is not None:
        (tmp_path / "home").mkdir()
        (tmp_path / "home" / "config.yaml").write_text(
            f"worktrees:\n  install_state_retention_days: {days}\n", encoding="utf-8")
    installs = tmp_path / "home" / "installs"
    state = _state(installs, "aaaa", tmp_path / "review" / "gone")
    two_days_ago = time.time() - 2 * 86400
    for path in sorted(state.rglob("*"), reverse=True) + [state]:
        os.utime(path, (two_days_ago, two_days_ago), follow_symlinks=False)
    assert (collect_orphan_install_states(installs) == [state]) is reclaimed
    assert state.exists() is not reclaimed


def _tool(path):
    """A tool directory; returns the digest an install of it records."""
    path.mkdir(parents=True)
    (path / "bin").write_text(path.name, encoding="utf-8")
    return tree_digest(path)


def _age(state, days):
    then = time.time() - days * 86400
    for path in sorted(state.rglob("*"), reverse=True) + [state]:
        os.utime(path, (then, then))


@pytest.mark.parametrize(("root_days", "profile_days", "reclaimed"), [(0, 14, False), (14, 0, True)])
def test_retention_comes_from_the_store_owner_not_the_active_profile(tmp_path, root_days, profile_days, reclaimed):
    """Every profile of a root shares ``<root>/installs``: the root's setting decides for all of
    them, whichever profile runs the collection."""
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override

    root = tmp_path / ".hermes"
    named = root / "profiles" / "work"
    named.mkdir(parents=True)
    for home, days in ((root, root_days), (named, profile_days)):
        if days is not None:
            (home / "config.yaml").write_text(
                f"worktrees:\n  install_state_retention_days: {days}\n", encoding="utf-8")
    token = set_hermes_home_override(named)
    try:
        installs = pm.environments.installs_root()
        assert installs == root / "installs"
        state = _state(installs, "aaaa", tmp_path / "unmounted" / "checkout")
        _age(state, 30)
        assert (collect_orphan_install_states(installs) == [state]) is reclaimed
    finally:
        reset_hermes_home_override(token)
    assert state.exists() is not reclaimed


def test_symlinked_installs_reads_retention_from_the_home_not_the_link_target(tmp_path):
    """``installs/`` moved to another disk via a symlink: the opt-out in the home's config still
    applies, and the link target's parent is not turned into a Hermes home."""
    root = tmp_path / "home"
    root.mkdir()
    (root / "config.yaml").write_text("worktrees:\n  install_state_retention_days: 0\n", encoding="utf-8")
    target = tmp_path / "bigdisk" / "installs"
    target.mkdir(parents=True)
    (root / "installs").symlink_to(target, target_is_directory=True)
    state = _state(root / "installs", "aaaa", tmp_path / "unmounted" / "checkout")
    _age(state, 30)
    assert collect_orphan_install_states(root / "installs") == []
    assert state.exists() and sorted(p.name for p in target.parent.iterdir()) == ["installs"]


def test_state_used_while_another_orphan_is_removed_is_kept(tmp_path, monkeypatch):
    """Candidates are listed before any removal starts; a state launched (lease taken and
    released) while an earlier, large orphan is still being removed is back in use."""
    import pm.install_states
    from hermes_cli.runtime_state import lease_directory

    installs = tmp_path / "home" / "installs"
    deleted = _state(installs, "aaaa", tmp_path / "home" / "cache" / "scratch" / "gone")
    used = _state(installs, "bbbb", tmp_path / "unmounted" / "checkout")
    (used / "environments" / "gen" / ".lease-managed").touch()
    _age(used, 30)
    rmtree = pm.install_states.shutil.rmtree

    def remove_then_launch(path, *args, **kwargs):
        if path == deleted / "environments":
            release = lease_directory(used / "environments" / "gen")
            release()
        return rmtree(path, *args, **kwargs)

    monkeypatch.setattr(pm.install_states.shutil, "rmtree", remove_then_launch)
    assert collect_orphan_install_states(installs) == [deleted]
    assert (used / "environments" / "gen" / "venv").is_dir()


def test_a_config_without_the_retention_key_never_reclaims(tmp_path, monkeypatch):
    """The fork never deletes by age unless asked (R6; upstream falls back to 14 days). The shipped default of 0
    hides this fallback, so the config here has no ``worktrees`` section at all."""
    monkeypatch.setattr("hermes_cli.config.load_config_readonly", dict)
    installs = tmp_path / "home" / "installs"
    state = _state(installs, "aaaa", tmp_path / "review" / "gone")
    _age(state, 365)
    assert collect_orphan_install_states(installs) == [] and state.is_dir()


@pytest.fixture
def gc_home(tmp_path, monkeypatch):
    """A home whose store holds a tool shared by a gone and a living install, one only the gone
    install pinned, and three installs of checkouts outside the home."""
    from pm import install, paths
    from pm.lock import Lockfile

    home = tmp_path / "home"
    store = home / "tools"
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(pm.environments, "installs_root", lambda: home / "installs")
    monkeypatch.setattr(paths, "store_root", lambda: store)
    monkeypatch.setattr(paths, "writable_store_root", lambda: store)
    monkeypatch.setattr(install, "_lockfile", lambda: Lockfile(tmp_path / "lock.json"))
    monkeypatch.setattr("pm.cli._lockfile", lambda: Lockfile(tmp_path / "lock.json"))
    present = tmp_path / "scratch" / "present"
    present.mkdir(parents=True)
    states = {key: _state(home / "installs", key, root) for key, root in (
        ("gone", tmp_path / "scratch" / "gone"), ("present", present), ("young", tmp_path / "scratch" / "young"))}
    for key in ("gone", "present"):
        _age(states[key], 2)
    (states["gone"] / "environments" / "gen" / "venv" / "big").write_bytes(b"x" * 3 * 1024 * 1024)
    # An abandoned lease file (its process was killed): neither a hold nor a use.
    lease_dir = states["gone"] / "leases" / "environments" / "gen"
    lease_dir.mkdir(parents=True)
    (lease_dir / "abandoned").touch()
    _age(states["gone"], 2)

    def row(entry, *owners):
        return {"entry": entry, "version": "1", "env": {}, "owners": list(owners), "digest": _tool(store / entry)}

    (store / "facts.json").parent.mkdir(parents=True, exist_ok=True)
    (store / "facts.json").write_text(json.dumps({"schema": 1, "packages": {
        "shared": {**row("shared-2", "gone", "present"), "previous": [row("shared-1", "young", "gone")]},
        "solo": row("solo-1", "gone"),
    }}), encoding="utf-8")
    return states, store


def _tree(root):
    return {str(p.relative_to(root)): p.lstat().st_mtime_ns if p.is_file() else None for p in root.rglob("*")
            if "lock" not in p.name}


def test_pm_gc_collects_an_install_whose_outside_checkout_is_gone(gc_home):
    from pm.cli import main

    states, store = gc_home
    # The automatic sweeps still cannot prove it deleted.
    assert collect_orphan_install_states(states["gone"].parent) == []

    assert _gc(main) == 0
    assert not states["gone"].exists()
    assert states["present"].is_dir() and states["young"].is_dir()
    packages = json.loads((store / "facts.json").read_text(encoding="utf-8"))["packages"]
    assert packages["shared"]["owners"] == ["present"]
    assert packages["shared"]["previous"][0]["owners"] == ["young"]
    assert "solo" not in packages
    assert (store / "shared-2").is_dir() and (store / "shared-1").is_dir() and not (store / "solo-1").exists()


def test_pm_gc_dry_run_lists_the_real_run_and_changes_nothing(gc_home, capsys):
    from pm.cli import main

    states, store = gc_home
    trees = (states["gone"].parent, store)  # loading the config scaffolds the rest of a fresh home
    before = [_tree(tree) for tree in trees]
    assert _gc(main, "--dry-run") == 0
    out = capsys.readouterr().out
    assert [_tree(tree) for tree in trees] == before
    assert f"would remove {states['gone']} (3.0 MiB): checkout " in out
    assert f"would remove {store / 'solo-1'} (0.0 MiB)" in out
    assert "would remove 2 item(s), 3.0 MiB" in out
    # The dry run must not count as a use that makes the real run keep the state.
    assert _gc(main) == 0
    assert not states["gone"].exists() and not (store / "solo-1").exists()


@pytest.mark.parametrize("lock", [".install.lock", "locks/install.lock"])
def test_pm_gc_dry_run_leaves_out_a_locked_install_and_its_tools(gc_home, capsys, lock):
    from pm.cli import main

    states, store = gc_home
    path = states["gone"] / lock
    path.parent.mkdir(exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    assert lock_fd(fd, wait=False)
    try:
        assert _gc(main, "--dry-run") == 0
        assert "would remove 0 item(s)" in capsys.readouterr().out
        assert _gc(main) == 0
        assert states["gone"].is_dir() and (store / "solo-1").is_dir()
    finally:
        os.close(fd)


def test_pm_gc_keeps_an_owner_another_install_root_still_holds(gc_home, tmp_path, monkeypatch, capsys):
    """The store is shared by two homes and the same checkout key has state in both."""
    from pm.cli import main

    states, store = gc_home
    other = tmp_path / "other" / "installs"
    monkeypatch.setattr(pm.environments, "installs_root", lambda: other)
    mine = _state(other, "gone", tmp_path / "scratch" / "gone")
    _age(mine, 2)
    before = (store / "facts.json").read_bytes()

    assert _gc(main, "--dry-run") == 0
    out = capsys.readouterr().out
    assert f"would remove {mine} " in out and "would remove 1 item(s)" in out
    assert _gc(main) == 0
    assert not mine.exists() and states["gone"].is_dir()
    assert (store / "facts.json").read_bytes() == before and (store / "solo-1").is_dir()


@pytest.mark.parametrize("stale", [[], ["already-pruned"]])
def test_pm_gc_claims_a_pinned_row_whose_last_living_owner_is_gone(gc_home, monkeypatch, tmp_path, stale):
    """``stale``: an owner whose state an automatic sweep removed without touching facts.json."""
    from pm.cli import main
    from pm.lock import Lockfile, install_owner

    states, store = gc_home
    facts = json.loads((store / "facts.json").read_text(encoding="utf-8"))
    facts["packages"]["solo"]["owners"] = [*stale, "gone"]
    (store / "facts.json").write_text(json.dumps(facts), encoding="utf-8")
    lock = Lockfile(tmp_path / "pins.json")
    lock.set_pin("solo", "1", {})
    monkeypatch.setattr("pm.cli._lockfile", lambda: lock)
    assert _gc(main) == 0
    assert not states["gone"].exists() and (store / "solo-1").is_dir()
    packages = json.loads((store / "facts.json").read_text(encoding="utf-8"))["packages"]
    assert packages["solo"]["owners"] == [*stale, install_owner()]
    # The claim is backed by state, so the gc of a checkout with another pin honours it.
    monkeypatch.setattr("pm.cli._lockfile", lambda: Lockfile(tmp_path / "lock.json"))
    assert _gc(main) == 0
    assert (store / "solo-1").is_dir()


@pytest.mark.platforms("windows")  # only there is the store root spelled extended-length
def test_pm_gc_dry_run_lists_the_tools_of_a_gone_install_on_windows(gc_home, capsys):
    from pm.cli import main

    _states, store = gc_home
    assert _gc(main, "--dry-run") == 0
    assert f"would remove {store / 'solo-1'} (" in capsys.readouterr().out


@pytest.mark.platforms("posix")  # Windows drops a trailing space from a directory name
def test_pm_gc_keeps_a_present_checkout_whose_name_ends_in_a_space(gc_home, tmp_path):
    from pm.cli import main

    states, _store = gc_home
    root = tmp_path / "scratch" / "review "
    root.mkdir()
    state = _state(states["gone"].parent, "spaced", root)
    _age(state, 2)
    assert _gc(main) == 0
    assert state.is_dir() and not states["gone"].exists()


def _gc(main, *flags):
    """The real parser, in this process instead of the isolated PM runtime."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("pm.runtime.is_runtime", lambda: True)
        return main(["gc", *flags])


@pytest.fixture
def tools_home(gc_home):
    """``gc_home`` plus a tool installed by hand, and one PM installed and then superseded."""
    from pm.lock import Facts

    states, store = gc_home
    _tool(store / "by-hand" / "v0.5.0")
    for version in ("1", "2"):
        Facts(store / "facts.json").record("faketool", version, f"faketool-{version}", {}, store,
                                           digest=_tool(store / f"faketool-{version}"))
    return states, store


def test_pm_gc_collects_only_tools_pm_installed(tools_home, capsys):
    from pm.cli import main

    _states, store = tools_home
    left_alone = f"left alone, not installed by pm: {store / 'by-hand'}\n"
    assert _gc(main, "--dry-run") == 0
    out = capsys.readouterr().out
    assert left_alone in out and "remove an unused one by hand" in out
    assert f"would remove {store / 'faketool-1'} " in out and f"would remove {store / 'by-hand'}" not in out

    assert _gc(main) == 0
    assert left_alone in capsys.readouterr().out
    assert (store / "by-hand" / "v0.5.0").is_dir() and (store / "faketool-2").is_dir()
    assert not (store / "faketool-1").exists()


@pytest.mark.parametrize("superseded", [True, False])
def test_pm_gc_leaves_a_tool_put_by_hand_under_the_name_of_one_pm_installed(tools_home, tmp_path, superseded):
    from pm.cli import main
    from pm.lock import Facts

    _states, store = tools_home
    name = "faketool-1" if superseded else "faketool-2"  # 2 is still recorded when it is replaced
    (store / name).rename(tmp_path / "moved-away")
    _tool(store / name / "v0.5.0")
    if not superseded:
        assert _gc(main) == 0  # must not vouch for the replacement
        Facts(store / "facts.json").record("faketool", "3", "faketool-3", {}, store, digest=_tool(store / "faketool-3"))
    assert _gc(main, "--only", str(store / name)) == 1
    assert _gc(main) == 0 and (store / name / "v0.5.0" / "bin").is_file()
    # What the mark vouches for is the tree PM installed: back under its name, it is collected.
    (store / name).rename(tmp_path / "by-hand")
    (tmp_path / "moved-away").rename(store / name)
    assert _gc(main) == 0 and not (store / name).exists()


def test_a_tool_recorded_before_marks_existed_is_collected_once_superseded(tools_home):
    import shutil

    from pm.cli import main
    from pm.lock import Facts
    from pm.store_door import MARKS

    _states, store = tools_home
    shutil.rmtree(store / MARKS)  # what a store written by an earlier release looks like
    Facts(store / "facts.json").record("faketool", "3", "faketool-3", {}, store, digest=_tool(store / "faketool-3"))
    assert _gc(main) == 0
    # faketool-2 was still on record when 3 replaced it; nothing vouches for 1 any more.
    assert not (store / "faketool-2").exists() and (store / "faketool-1").is_dir()


def test_pm_gc_installs_touches_no_tool(tools_home, capsys):
    from pm.cli import main

    states, store = tools_home
    before = _tree(store)
    assert _gc(main, "--installs", "--dry-run") == 0
    out = capsys.readouterr().out
    assert f"would remove {states['gone']} " in out and "would remove 1 item(s)" in out
    assert states["gone"].is_dir()
    assert _gc(main, "--installs") == 0
    assert not states["gone"].exists() and states["present"].is_dir() and states["young"].is_dir()
    assert _tree(store) == before


@pytest.mark.parametrize("kept, reason", [
    ("tools/by-hand", "not installed by pm"), ("tools/faketool-2", "a full gc would keep it"),
    ("tools/shared-2", "a full gc would keep it"), ("installs/present", "a full gc would keep it"),
    ("tools/missing", "no such path")])
def test_pm_gc_only_refuses_what_a_full_run_keeps(tools_home, capsys, kept, reason):
    from pm.cli import main

    _states, store = tools_home
    path = store.parent / kept
    trees = (store, store.parent / "installs")
    before = [_tree(tree) for tree in trees]
    assert _gc(main, "--only", str(store / "faketool-1"), str(path)) == 1
    assert f"{path}: {reason}\n" in capsys.readouterr().out
    after = [_tree(tree) for tree in trees]
    assert after == before


def test_pm_gc_only_collects_exactly_the_listed_items(tools_home, capsys, monkeypatch):
    from pm.cli import main

    states, store = tools_home
    # solo-1 is garbage only because a full run would also remove the install that pinned it.
    monkeypatch.chdir(store)
    assert _gc(main, "--only", "solo-1/", "--dry-run") == 0
    assert "would remove 1 item(s)" in capsys.readouterr().out and (store / "solo-1").is_dir()
    assert _gc(main, "--only", "solo-1/") == 0
    assert "removed 1 of 1 item(s)" in capsys.readouterr().out
    assert not (store / "solo-1").exists() and states["gone"].is_dir() and (store / "faketool-1").is_dir()
    packages = json.loads((store / "facts.json").read_text(encoding="utf-8"))["packages"]
    assert "solo" not in packages and packages["shared"]["owners"] == ["gone", "present"]

    assert _gc(main, "--only", str(states["gone"]), "--only", str(store / "faketool-1")) == 0
    assert not states["gone"].exists() and not (store / "faketool-1").exists()
    assert (store / "by-hand").is_dir() and (store / "faketool-2").is_dir()


@pytest.mark.platforms("posix")  # Windows itself drops ``link/..`` before it follows the link
def test_pm_gc_only_follows_a_link_before_dotdot(tools_home, tmp_path, capsys):
    from pm.cli import main

    _states, store = tools_home
    other = tmp_path / "other"
    (other / "subdir").mkdir(parents=True)
    _tool(other / "faketool-1")
    (store / "link").symlink_to(other / "subdir")
    before = _tree(store), _tree(other)
    named = [f"{store}/link/../faketool-1", f"{store}/missing/../faketool-1", ""]  # the first is other/faketool-1
    for path, reason in zip(named, ("a full gc would keep it", "no such path", "no such path")):
        assert _gc(main, "--only", path) == 1
        assert f"✗ {path}: {reason}\n" in capsys.readouterr().out
    assert (_tree(store), _tree(other)) == before


def _hold(patch, *held):
    """A hold (a running process mapping a file) on the trees whose ``bin`` reads one of *held*: they can be
    renamed, not deleted."""
    from pm import store_door

    remove = store_door._Folder.remove_tree

    def refuse(folder, name):
        if (folder.path / name / "bin").read_text(encoding="utf-8") in held:
            raise PermissionError(13, "in use")
        remove(folder, name)

    patch.setattr(store_door._Folder, "remove_tree", refuse)


def test_pm_gc_only_reports_the_tree_it_could_not_remove(tools_home, monkeypatch, capsys):
    from pm.cli import main

    states, store = tools_home
    _hold(monkeypatch, "faketool-1")
    removed = (states["gone"], store / "solo-1")
    assert _gc(main, "--only", str(store / "faketool-1"), *map(str, removed)) == 1
    out = capsys.readouterr().out
    [left] = store.glob(".reclaim-*")
    assert (left / "bin").read_text(encoding="utf-8") == "faketool-1" and f"✗ left {left}: " in out
    assert "removed 2 of 3 item(s)" in out and f"removed {store / 'faketool-1'}\n" not in out
    assert all(f"removed {path}\n" in out and not path.exists() for path in removed)
    # Nothing recorded a digest for what is left, so gc lists it and does not take it for its own.
    assert _gc(main, "--only", str(left)) == 1 and left.is_dir()
    assert f"✗ {left}: set aside by pm" in capsys.readouterr().out


def test_a_full_gc_does_not_count_a_tree_it_could_not_remove(tools_home, monkeypatch, capsys):
    from pm.cli import main

    _states, store = tools_home
    _hold(monkeypatch, "faketool-1", "solo-1")
    assert _gc(main) == 1
    out = capsys.readouterr().out
    trees = list(store.glob(".reclaim-*"))
    assert len(trees) == 2 and all(f"what is left is {tree}: " in out for tree in trees)
    assert "gc: removed 0, " in out


# Everything gc knows a tree by. Each leaves its evidence in place and returns the tree's name.
def _superseded(store, _tmp_path):
    return "faketool-1"  # its mark


def _dropped_row(store, _tmp_path):
    return "solo-1"  # the facts row this very run drops


def _stage(store, _tmp_path):
    _tool(store / "staged-1")
    (store / "staged-1" / ".pm-stage-pin.json").write_text("{}", encoding="utf-8")
    return "staged-1"


def _cached_archive(store, _tmp_path):
    name = f"fetch-{hashlib.sha256(b'archive').hexdigest()}"
    (store / name).mkdir()
    (store / name / "bin").write_bytes(b"archive")
    return name


def _scratch(store, _tmp_path):
    _tool(store / ".staging-killed")
    return ".staging-killed"


def _set_aside(store, _tmp_path):
    _tool(store / ".reclaim-0123456789abcdef0123456789abcdef")
    return ".reclaim-0123456789abcdef0123456789abcdef"


def _linked(store, tmp_path):
    digest = _tool(tmp_path / "elsewhere")
    (store / "linked-1").symlink_to(tmp_path / "elsewhere", target_is_directory=True)
    (store / ".installed-by-pm" / "linked-1").write_text(digest, encoding="utf-8")
    return "linked-1"


@pytest.mark.parametrize("changed", ["edited", "added", "removed"])
@pytest.mark.parametrize("evidence", [_superseded, _dropped_row, _stage, _cached_archive, _scratch, _set_aside, _linked])
def test_no_evidence_lets_gc_delete_files_changed_by_hand(tools_home, tmp_path, capsys, evidence, changed):
    from pm.cli import main

    _states, store = tools_home
    tree = store / evidence(store, tmp_path)
    if changed == "edited":
        (tree / "bin").write_text("mine", encoding="utf-8")
    elif changed == "added":
        (tree / "notes").write_text("mine", encoding="utf-8")
    else:
        (tree / "bin").unlink()
    before = _tree(tree)
    for flags in (("--dry-run",), ()):
        assert _gc(main, *flags) == 0
        out = capsys.readouterr().out
        assert f": {tree}\n" in out and f"would remove {tree} " not in out
        assert _tree(tree) == before
    assert _gc(main, "--only", str(tree)) == 1 and _tree(tree) == before


@pytest.mark.parametrize("evidence, collected", [
    (_superseded, True), (_dropped_row, True), (_cached_archive, True),
    (_stage, False), (_scratch, False), (_set_aside, False), (_linked, False)])
def test_gc_collects_untouched_trees_only_where_pm_recorded_their_digest(tools_home, tmp_path, evidence, collected):
    from pm.cli import main

    _states, store = tools_home
    tree = store / evidence(store, tmp_path)
    assert _gc(main) == 0
    assert tree.exists() is not collected
    assert not collected or not (store / ".installed-by-pm" / tree.name).exists()


def test_the_tree_deleted_is_the_tree_judged(tools_home, tmp_path, monkeypatch):
    """The entry is swapped for another while its files are being hashed."""
    from pm import store_door
    from pm.cli import main

    _states, store = tools_home
    matches = store_door.digest_matches

    def swap(entry, digest):
        answer = matches(entry, digest)
        if entry.name == "faketool-1":
            entry.rename(tmp_path / "judged")
            _tool(entry / "mine")
        return answer

    monkeypatch.setattr(store_door, "digest_matches", swap)
    assert _gc(main) == 0
    assert (store / "faketool-1" / "mine" / "bin").is_file()


@pytest.mark.parametrize("only", [False, True])
@pytest.mark.parametrize("change", ["file added", "tree swapped", "link swapped in"])
def test_what_changed_until_the_tree_left_its_name_goes_back(tools_home, tmp_path, monkeypatch, capsys, change, only):
    """The change comes after gc judged the tree and before gc moves it."""
    from pm import store_door
    from pm.cli import main

    _states, store = tools_home
    tree, outside, rename = store / "faketool-1", tmp_path / "outside", store_door._Folder.rename
    _tool(outside)

    def late(folder, name, to):
        if name == "faketool-1":
            if change == "file added":
                (tree / "notes").write_text("mine", encoding="utf-8")
            else:
                tree.rename(tmp_path / "judged")
                if change == "tree swapped":
                    _tool(tree / "mine")
                else:
                    tree.symlink_to(outside, target_is_directory=True)
        rename(folder, name, to)

    monkeypatch.setattr(store_door._Folder, "rename", late)
    assert _gc(main, *(["--only", str(tree)] if only else [])) == (1 if only else 0)
    out = capsys.readouterr().out
    kept = {"file added": tree / "notes", "tree swapped": tree / "mine" / "bin", "link swapped in": tree / "bin"}[change]
    assert kept.is_file() and (outside / "bin").is_file() and tree.is_symlink() == (change == "link swapped in")
    assert (f"✗ left {tree}: " if only else f"left alone, not installed by pm: {tree}\n") in out
    assert f"removed {tree}\n" not in out and "removed faketool-1\n" not in out
    assert not [*store.glob(".reclaim-*"), *store.glob(".checking-*")]


@pytest.mark.parametrize("edit", ["while it is hashed", "interrupted"])
def test_an_edit_or_an_interrupt_while_gc_hashes_keeps_the_tree(tools_home, monkeypatch, edit):
    """``bin`` is edited once it was hashed, while a later file is still being read."""
    import builtins

    from pm import store as pm_store
    from pm.cli import main
    from pm.store_door import change

    _states, store = tools_home
    tree, once = store / "probe-1", []
    _tool(tree)
    (tree / "later").write_text("read last", encoding="utf-8")
    change(store, mark={"probe-1": tree_digest(tree)})

    def reading(path, *args, **kwargs):
        if Path(path).name == "later":
            if edit == "interrupted" and Path(path).parent != tree:  # the second time, set aside
                raise KeyboardInterrupt
            if edit != "interrupted" and not once:
                once.append((tree / "bin").write_text("my edit", encoding="utf-8"))
        return builtins.open(path, *args, **kwargs)

    monkeypatch.setattr(pm_store, "open", reading, raising=False)
    if edit == "interrupted":
        with pytest.raises(KeyboardInterrupt):
            _gc(main)
    else:
        assert _gc(main) == 0 and once
    assert (tree / "bin").read_text(encoding="utf-8") == ("probe-1" if edit == "interrupted" else "my edit")


def test_a_tree_that_cannot_go_back_is_named_and_no_install_deletes_it(tools_home, monkeypatch, capsys):
    from pm import store_door
    from pm.cli import main
    from pm.install import _reclaim_set_aside
    from pm.store import Store

    _states, store = tools_home
    tree, rename = store / "faketool-1", store_door._Folder.rename

    def late(folder, name, to):
        if name == "faketool-1":
            (tree / "notes").write_text("mine", encoding="utf-8")
        rename(folder, name, to)
        if name == "faketool-1":
            _tool(tree / "new")  # its name is taken again at once

    monkeypatch.setattr(store_door._Folder, "rename", late)
    assert _gc(main) == 1
    [moved] = store.glob(".checking-*-faketool-1")
    assert f"what is left is {moved}: " in capsys.readouterr().out
    _reclaim_set_aside(Store(store))
    assert (moved / "notes").is_file() and (tree / "new" / "bin").is_file()
    assert _gc(main, "--dry-run") == 0
    assert f"moved here by a gc that was interrupted; rename it back, or remove it by hand: {moved}\n" in capsys.readouterr().out


@pytest.mark.parametrize("evidence", [_superseded, _dropped_row])
@pytest.mark.parametrize("change", ["merged", "text to link"])
def test_a_tree_whose_bytes_only_moved_is_not_the_one_pm_installed(tools_home, evidence, change):
    """Both changes keep the names and contents, run together, exactly as they were."""
    from pm.cli import main
    from pm.lock import Facts

    _states, store = tools_home
    tree = store / evidence(store, None)
    (tree / "lib").write_text("more", encoding="utf-8")
    facts = json.loads((store / "facts.json").read_text(encoding="utf-8"))
    facts["packages"]["solo"]["digest"] = tree_digest(store / "solo-1")
    (store / "facts.json").write_text(json.dumps(facts), encoding="utf-8")
    Facts(store / "facts.json")._mark_installed([{"entry": tree.name, "digest": tree_digest(tree)}])
    if change == "merged":
        (tree / "bin").write_bytes((tree / "bin").read_bytes() + b"lib\0more")
        (tree / "lib").unlink()
    else:
        (tree / "lib").unlink()
        (tree / "lib").symlink_to("more")
    before = _tree(tree)
    assert _gc(main) == 0 and _tree(tree) == before
    assert _gc(main, "--only", str(tree)) == 1 and _tree(tree) == before


def _untyped(tree):
    """What releases before the typed digest recorded for *tree*."""
    digest = hashlib.sha256()
    for path in sorted(p for p in tree.rglob("*") if p.is_file()):
        digest.update(path.relative_to(tree).as_posix().encode() + b"\0" + path.read_bytes())
    return digest.hexdigest()


def test_a_digest_an_earlier_release_recorded_still_proves_its_tool(tools_home):
    from pm.cli import main
    from pm.lock import Facts
    from pm.store import digest_matches

    _states, store = tools_home
    assert _untyped(store / "faketool-2") != tree_digest(store / "faketool-2")
    for version in ("7", "8", "9"):
        entry = store / f"faketool-{version}"
        _tool(entry)
        old = _untyped(entry)
        assert digest_matches(entry, old)
        Facts(store / "facts.json").record("faketool", version, entry.name, {}, store, digest=old)
    (store / "faketool-8" / "bin").write_text("mine", encoding="utf-8")
    assert _gc(main) == 0
    assert not (store / "faketool-7").exists()
    assert (store / "faketool-8").is_dir() and (store / "faketool-9").is_dir()


@pytest.mark.platforms("posix")
@pytest.mark.skipif(getattr(os, "geteuid", lambda: 1)() == 0, reason="root ignores directory modes")
@pytest.mark.parametrize("flags", [["--installs"], [], ["--only"]])
def test_every_gc_fails_and_names_an_install_state_it_half_removed(gc_home, capsys, flags):
    from pm.cli import main

    states, _store = gc_home
    gone = states["gone"]
    stuck = gone / "environments" / "gen" / "venv"
    (gone / "other").mkdir()
    _age(gone, 2)
    stuck.chmod(0o500)
    try:
        assert _gc(main, *flags, *([str(gone)] if flags == ["--only"] else [])) == 1
        assert f"✗ left {gone}: " in capsys.readouterr().out and gone.is_dir()
    finally:
        stuck.chmod(0o700)
    _age(gone, 2)
    assert _gc(main, "--installs") == 0 and not gone.exists()


def test_a_full_gc_fails_and_names_a_partial_it_could_not_remove(gc_home, tmp_path, monkeypatch, capsys):
    from pm import paths
    from pm.cli import main

    partials, unlink = tmp_path / "partials", Path.unlink
    partials.mkdir()
    for name in ("held.part", "idle.part"):
        (partials / name).touch()
        os.utime(partials / name, (1, 1))

    def held(path, **kwargs):
        if path.name == "held.part":
            raise PermissionError(13, "in use", str(path))
        unlink(path, **kwargs)

    monkeypatch.setattr(paths, "partials_root", lambda: partials)
    monkeypatch.setattr(Path, "unlink", held)
    assert _gc(main) == 1
    assert f"✗ left {partials / 'held.part'}: " in capsys.readouterr().out
    assert (partials / "held.part").exists() and not (partials / "idle.part").exists()


@pytest.mark.platforms("posix")
@pytest.mark.parametrize("evidence", [_superseded, _dropped_row, _cached_archive])
@pytest.mark.parametrize("odd", ["pipe", "socket", "link target", "pipe in __pycache__"])
def test_a_tree_holding_an_odd_file_is_left_alone_unopened(tools_home, tmp_path, monkeypatch, capsys, evidence, odd):
    import socket

    from pm.cli import main

    _states, store = tools_home
    tree = store / evidence(store, tmp_path)
    if odd == "link target":
        os.symlink(b"/nowhere/\xff\xfe", os.fsencode(tree / "odd"))
    elif odd == "socket":
        monkeypatch.chdir(tree)  # a socket's path must be short
        with socket.socket(socket.AF_UNIX) as server:
            server.bind("odd")
    else:
        folder = tree / "__pycache__" if "__pycache__" in odd else tree
        folder.mkdir(exist_ok=True)
        os.mkfifo(folder / "odd")  # opening it would hang this test
    before = sorted(os.listdir(tree))
    for flags in (("--dry-run",), ()):
        assert _gc(main, *flags) == 0
        assert f"left alone, not installed by pm: {tree}\n" in capsys.readouterr().out
    assert _gc(main, "--only", str(tree)) == 1 and sorted(os.listdir(tree)) == before
    others = {"faketool-1", "solo-1"} - {tree.name}
    assert not any((store / name).exists() for name in others)


def _assert_kept_as_in_use(store, name, capsys):
    from pm.cli import main

    assert _gc(main, "--dry-run") == 0
    assert name not in capsys.readouterr().out
    assert _gc(main) == 0 and (store / name / "bin").is_file()
    assert _gc(main, "--only", str(store / name)) == 1 and (store / name / "bin").is_file()
    assert "a full gc would keep it" in capsys.readouterr().out


@pytest.mark.platforms("macos", "windows")  # their disks ignore case
def test_the_tool_in_use_is_kept_when_only_the_case_of_its_name_changed(tools_home, capsys):
    _states, store = tools_home
    (store / "faketool-2").rename(store / "Faketool-2")
    if not (store / "faketool-2").exists():
        pytest.skip("this disk tells case apart")
    _assert_kept_as_in_use(store, "Faketool-2", capsys)


@pytest.mark.platforms("posix")
def test_the_tool_in_use_is_kept_when_its_recorded_name_is_a_link_to_it(tools_home, capsys):
    from pm.store_door import change

    _states, store = tools_home
    (store / "faketool-2").rename(store / "renamed-2")
    (store / "faketool-2").symlink_to(store / "renamed-2", target_is_directory=True)
    change(store, mark={"renamed-2": tree_digest(store / "renamed-2")})
    _assert_kept_as_in_use(store, "renamed-2", capsys)


# Tree removals in pm/ that are not gc's of a tool: (module, function).
_OTHER_REMOVALS = {
    # An install's own slot, scratch, archives and set-aside trees, under the lock it holds.
    ("install.py", "_remove_entry"), ("install.py", "_discard_entry"), ("install.py", "_reclaim_set_aside"),
    ("install.py", "_remove_downloads"), ("install.py", "_restore_previous_entry"), ("install.py", "_publish_entry"),
    ("install.py", "_settle_previous_entry"), ("install.py", "_install"), ("build_operations.py", "prepare_tools"),
    ("store.py", "extract"), ("store.py", "Store.fetch_many"), ("store.py", "Store.scratch"),
    # Inside a tree that is still being staged.
    ("packages.py", "_copy_seed_link"), ("packages.py", "Pnpm.unpack"), ("packages.py", "Git.unpack"),
    ("packages.py", "CuaDriver.stage"), ("packages.py", "_unpack_vc_runtime"), ("packages.py", "LlamaCpp.stage"),
    ("packages.py", "LlamaCppCuda.stage"),
    # Outside tools/: install states, Python environments, PM runtimes, uv's cache, build outputs.
    ("install_states.py", "_remove_contents"), ("install_states.py", "collect_orphan_install_states"),
    ("environment.py", "_fresh_build"), ("environments.py", "record_activation_inputs"),
    ("operations.py", "stage_manager_runtime"), ("operations.py", "_reclaim"), ("operations.py", "_ensure_pooled"),
    ("operations.py", "_ensure_generation"), ("packages.py", "Venv.apply"), ("recovery.py", "_select_image_environment"),
    ("recovery.py", "_free_a_full_volume"), ("runtime.py", "prepare_runtime"),
    ("runtime.py", "collect_runtime_generations"), ("uv_cache_health.py", "remove_corrupt_entries"),
    ("uv_cache_prune.py", "prune_uv_cache_to_lock"),
    ("filesystem.py", "remove_tree"),
}


def test_only_the_store_door_deletes_tools_for_gc_or_touches_the_marks():
    """An operator's rule: a new deletion in pm/ goes through pm/store_door.py, or is listed above with why
    it cannot reach a tool gc judges. pm/cli.py, where gc lives, has none."""
    import ast

    removers = {"rmtree", "remove_tree", "removedirs", "_remove_entry", "_discard_entry", "_reclaim_set_aside"}
    found, marks = set(), set()

    def visit(node, module, scope):
        for child in ast.iter_child_nodes(node):
            inner = scope
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                inner = f"{scope}.{child.name}".lstrip(".")
            elif isinstance(child, ast.Call):
                name = getattr(child.func, "attr", getattr(child.func, "id", None))
                if name in removers:
                    found.add((module, scope))
            elif isinstance(child, ast.Constant) and child.value == ".installed-by-pm":
                marks.add(module)
            elif isinstance(child, ast.alias) and child.name == "MARKS":
                marks.add(module)
            visit(child, module, inner)

    root = Path(__file__).parents[2] / "pm"
    for path in root.rglob("*.py"):
        visit(ast.parse(path.read_text(encoding="utf-8")), path.relative_to(root).as_posix(), "")
    assert marks == {"store_door.py"}
    assert {site for site in found if site[0] != "store_door.py"} <= _OTHER_REMOVALS


@pytest.mark.platforms("posix")
@pytest.mark.parametrize("linked", ["mark", "directory"])
def test_marking_a_tool_never_writes_or_deletes_through_a_link(tools_home, tmp_path, capsys, linked):
    from pm.cli import main
    from pm.store_door import MARKS

    _states, store = tools_home
    marks, outside = store / MARKS, tmp_path / "outside"
    outside.mkdir()
    for name in ("faketool-1", "faketool-2", "no-such-tool"):
        (outside / name).write_text("not pm's", encoding="utf-8")
    if linked == "directory":
        marks.rename(tmp_path / "moved-away")
        marks.symlink_to(outside)
    else:
        (marks / "faketool-2").unlink()
        (marks / "faketool-2").symlink_to(outside / "faketool-2")
    before = _tree(outside)
    assert _gc(main) == 0  # marks every recorded entry and deletes faketool-1, with its mark
    assert _tree(outside) == before
    assert "not marking faketool-2 as installed by pm" in capsys.readouterr().err
    assert (store / "faketool-2").is_dir()


def test_a_name_that_leaves_the_store_is_refused_and_does_not_stop_the_others(tools_home, tmp_path):
    from pm.store_door import MARKS, change

    _states, store = tools_home
    _tool(store.parent / "outside")
    results = change(store, mark={"../outside": "0" * 64, "faketool-2": "0" * 64})
    assert results["../outside"].path is None and results["../outside"].error
    assert results["faketool-2"].path == store / MARKS / "faketool-2"
    assert not (store / "outside").exists() and (store.parent / "outside" / "bin").is_file()

    elsewhere = tmp_path / "elsewhere"
    victims = {"../outside": tree_digest(store.parent / "outside"), str(elsewhere): _tool(elsewhere)}
    results = change(store, delete={**victims, "faketool-1": None})
    assert all(results[name].path is not None and not results[name].owned for name in victims)
    assert (store.parent / "outside" / "bin").is_file() and (elsewhere / "bin").is_file()
    assert results["faketool-1"].path is None and not (store / "faketool-1").exists()


def test_a_mark_is_replaced_not_written_in_place(tools_home, tmp_path):
    from pm.store_door import MARKS, change

    _states, store = tools_home
    mark, other = store / MARKS / "faketool-2", tmp_path / "other"
    os.link(mark, other)  # another name for the same file sees an in-place write
    before = other.read_text(encoding="utf-8")
    assert change(store, mark={"faketool-2": "0" * 64})["faketool-2"].path == mark
    assert mark.read_text(encoding="utf-8") == "0" * 64 and other.read_text(encoding="utf-8") == before


def _bare_gc(home, *flags):
    """``pm gc`` as a source checkout runs it: a new process that is not the PM runtime."""
    env = {**os.environ, "HERMES_HOME": str(home), "HERMES_RUNTIME_DIR": str(home / "tools"), "PYTHONUTF8": "1"}
    return subprocess.run([sys.executable, "-m", "pm.cli", "gc", *flags], env=env, capture_output=True, text=True,
                          encoding="utf-8", cwd=Path(__file__).parents[2], timeout=120, check=False)


@pytest.mark.parametrize("flags", [("--dry-run",), ("--installs", "--dry-run"), ("--installs",),
                                   ("--only", "nothing", "--dry-run")])
def test_a_gc_that_must_not_touch_tools_prepares_no_runtime(tmp_path, flags):
    store = tmp_path / "home" / "tools"
    store.mkdir(parents=True)
    ran = _bare_gc(store.parent, *flags)
    assert ran.returncode == ("--only" in flags), ran.stderr
    assert "gc: " in ran.stdout and "Preparing" not in ran.stderr
    assert list(store.iterdir()) == []

    (store / "facts.json").write_text("{broken", encoding="utf-8")
    ran = _bare_gc(store.parent, *flags)
    assert ran.returncode == ("--installs" not in flags) and "Traceback" not in ran.stderr
    assert ("cannot read" in ran.stderr) == ("--installs" not in flags)
    assert [(p.name, p.read_text(encoding="utf-8")) for p in store.iterdir()] == [("facts.json", "{broken")]
