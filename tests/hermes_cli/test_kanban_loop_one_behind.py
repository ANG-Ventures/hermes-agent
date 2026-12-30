"""A pool host that is one runtime deploy behind still runs worker loops, at the commit it has (t_17bbd9ce)."""
from __future__ import annotations

import os
import shutil
import subprocess
import textwrap

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_loop_host as loop_host
from hermes_cli import kanban_loop_stub as stub_mod

from tests.hermes_cli import test_kanban_loop_host as rig
from tests.hermes_cli.test_kanban_loop_host import (
    _REAL_SPAWN, COMMIT, REPO, _capture, _git, _is_stub, _switch, _table)
from tests.hermes_cli.test_kanban_pause_hold import _no_real_spawn, home  # noqa: F401  (fixtures)

card, root = rig.card, rig.root         # fixtures
pytestmark = pytest.mark.platforms("linux", "macos")

BEFORE, NOW = COMMIT, "b" * 40


def _deployed(monkeypatch, now=NOW, before=BEFORE):
    monkeypatch.setattr(stub_mod, "runtime_commit", lambda: now)
    monkeypatch.setattr(stub_mod, "previous_commit", lambda: before, raising=False)     # so the base fails on behaviour


def _behind(root, *behind, green=(), at=BEFORE, now=NOW):
    """The table saved after the deploy of ``now``: ``behind`` hosts still have only ``at``, the one deployed before it."""
    _table(root, *green, commit=now)
    path = root / "state" / loop_host.READINESS_FILE
    path.write_text(path.read_text(encoding="utf-8").replace(
        "\nGreen in every", f"\nGreen one deploy behind, at {at}: {', '.join(behind)}\n\nGreen in every"), encoding="utf-8")


@pytest.mark.parametrize("body", ["do it", "do it\nloop: host\n"])
def test_a_host_one_deploy_behind_runs_the_loop_at_the_commit_it_has(card, root, monkeypatch, tmp_path, body):
    """2026-12-26 23:56 (t_17bbd9ce): no host had the new generation for 21 minutes, and no worker started anywhere."""
    _switch(root, monkeypatch, "pool-1")
    _deployed(monkeypatch)
    assert loop_host.fit_hosts(body) == {"pool-1"}
    _deployed(monkeypatch, now=BEFORE, before=None)

    def commit():
        got = _capture(_REAL_SPAWN, monkeypatch, tmp_path, body)
        return got["kw"]["env"].get(stub_mod.COMMIT_ENV) if _is_stub(got) else None

    assert commit() == BEFORE
    _deployed(monkeypatch)
    assert commit() == BEFORE               # no table for the new commit yet
    _behind(root, "ace-ai", "pool-1")
    assert commit() == BEFORE               # the new table: the host still has only the one before
    _table(root, "pool-1", commit=NOW)
    assert commit() == NOW


@pytest.mark.parametrize("body", ["do it", "do it\nloop: host\n"])
def test_a_host_two_deploys_behind_runs_no_loop(card, root, monkeypatch, tmp_path, body):
    _switch(root, monkeypatch, "pool-1")
    _behind(root, "pool-1", green=["ace-ai"])
    _deployed(monkeypatch, now="c" * 40, before=NOW)        # the next deploy, before its table: pool-1 is two behind
    assert loop_host.fit_hosts(body) == {"ace-ai"} and loop_host.commit_on("ace-ai") == NOW
    assert not _is_stub(_capture(_REAL_SPAWN, monkeypatch, tmp_path, body))
    _deployed(monkeypatch, now="d" * 40, before="c" * 40)
    assert loop_host.fit_hosts(body) == frozenset()


def test_a_refusal_counts_for_the_commit_that_host_would_run(card, root, monkeypatch):
    _switch(root, monkeypatch)
    _deployed(monkeypatch)
    _behind(root, "pool-1", green=["ace-ai"])
    with kb.connect_closing() as conn:
        for host in ("pool-1", "ace-ai"):
            kb._append_event(conn, card, stub_mod.REFUSED, {"host": host, "commit": BEFORE, "rc": 96})
        assert loop_host.refused_by(conn, card) == {"pool-1"}
        _table(root, "ace-ai", "pool-1", commit=NOW)        # its next sync brought the new one: asked again
        assert loop_host.refused_by(conn, card) == frozenset()


def test_the_previous_commit_is_the_one_deployed_before_and_never_one_that_was_rolled_back(tmp_path, monkeypatch):
    def deploy(name):
        _git(tmp_path, "commit", "-q", "--allow-empty", "-m", name)
        return subprocess.run(["git", "-C", str(tmp_path), "rev-parse", "HEAD"], check=True, capture_output=True,
                              text=True, timeout=60).stdout.strip()

    def now():
        return stub_mod.runtime_commit(), stub_mod.previous_commit()

    monkeypatch.setattr(stub_mod, "ROOT", tmp_path)
    assert stub_mod.previous_commit() is None
    _git(tmp_path, "init", "-q")
    first = deploy("W")
    assert now() == (first, None)
    good, bad = deploy("X"), deploy("Y")
    _git(tmp_path, "checkout", "-q", "--detach")            # a line in the log, not a move
    assert now() == (bad, good)
    _git(tmp_path, "reset", "-q", "--hard", good)           # the rollback: a host with only ``bad`` runs no loop
    assert now() == (good, first)
    fixed = deploy("Z")
    assert now() == (fixed, good)
    log = tmp_path / ".git" / "logs" / "HEAD"
    log.write_text(log.read_text(encoding="utf-8").splitlines(keepends=True)[0], encoding="utf-8")
    assert now() == (fixed, None)                           # the log does not name HEAD: nothing to go by
    log.unlink()
    assert now() == (fixed, None)


def test_the_stub_for_a_host_one_behind_is_that_commits_own(tmp_path):
    """Both ends of the protocol are one commit: the older commit's stub, its lazy imports and its answer to which."""
    package = tmp_path / "hermes_cli"
    package.mkdir()
    for name in ("__init__", "_startup_fast", "checkout_bytecode", "pinned_imports"):
        shutil.copy(REPO / "hermes_cli" / f"{name}.py", package)
    (package / "kanban_loop_stub.py").write_text(textwrap.dedent("""
        import os, sys
        def runtime_commit():
            return "the tree's"
        def main():
            from hermes_cli.wire import SAYS
            print(SAYS, runtime_commit(), sys.argv[1:], os.environ.get("HERMES_KANBAN_LOOP_COMMIT"))
            return 7
    """), encoding="utf-8")
    (package / "wire.py").write_text("SAYS = 'old'\n", encoding="utf-8")
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-qm", "X")
    old = subprocess.run(["git", "-C", str(tmp_path), "rev-parse", "HEAD"], check=True, capture_output=True, text=True,
                         timeout=60).stdout.strip()
    shutil.copy(REPO / "hermes_cli" / "kanban_loop_stub.py", package)
    (package / "wire.py").write_text("SAYS = 'new'\n", encoding="utf-8")
    _git(tmp_path, "commit", "-qam", "Y")
    got = subprocess.run([*stub_mod.stub_argv(["-p", "alpha"])], capture_output=True, text=True, timeout=120,
                         env={**os.environ, "PYTHONPATH": str(tmp_path), stub_mod.COMMIT_ENV: old})
    assert (got.returncode, got.stdout) == (7, f"old {old} ['-p', 'alpha'] None\n"), got.stderr


def test_a_commit_floor_leaves_out_the_hosts_whose_commit_lacks_it(root, monkeypatch, tmp_path):
    """Prism c545afb759f4: a host one deploy behind ran loops without the security fix of the new commit for up to half
    an hour. ``state/loop-host-commit-floor`` names the commit every loop must have."""
    def deploy(name):
        _git(tmp_path, "commit", "-q", "--allow-empty", "-m", name)
        return subprocess.run(["git", "-C", str(tmp_path), "rev-parse", "HEAD"], check=True, capture_output=True,
                              text=True, timeout=60).stdout.strip()

    _git(tmp_path, "init", "-q")
    before, fix = deploy("before"), deploy("the fix")
    _git(tmp_path, "checkout", "-q", "--detach", before)
    aside = deploy("on no deployed line")
    _git(tmp_path, "checkout", "-q", "--detach", fix)
    _switch(root, monkeypatch)
    monkeypatch.setattr(stub_mod, "ROOT", tmp_path)
    _deployed(monkeypatch, now=fix, before=before)
    _behind(root, "pool-1", green=["ace-ai"], at=before, now=fix)
    floor = root / "state" / loop_host.FLOOR_FILE

    def fit(text=None):
        loop_host._CONTAINS.clear()
        floor.unlink(missing_ok=True)
        if text is not None:
            floor.write_text(text, encoding="utf-8")
        return loop_host.fit_hosts("do it")

    assert fit() == {"ace-ai", "pool-1"}                    # no file: a host one deploy behind still counts
    assert fit(fix + "\n") == {"ace-ai"}                    # the floor is the new commit: the behind host is not offered
    assert fit(before) == {"ace-ai", "pool-1"}
    assert fit("not a sha") == {"ace-ai"}                   # unreadable, or a commit this tree does not know:
    assert fit("c" * 40) == {"ace-ai"}                      # only the hosts that are behind go
    assert fit(aside) == frozenset()                        # the deployed commit itself is proven not to have it
    floor.unlink()
    floor.mkdir()
    loop_host._CONTAINS.clear()
    assert loop_host.fit_hosts("do it") == {"ace-ai"}       # it cannot be read
    floor.rmdir()
    assert fit() == {"ace-ai", "pool-1"}


def test_a_table_for_the_commit_before_counts_only_while_that_commit_has_the_floor(root, monkeypatch, tmp_path):
    """Right after the deploy of the fix the saved table is still about the commit before it."""
    def deploy(name):
        _git(tmp_path, "commit", "-q", "--allow-empty", "-m", name)
        return subprocess.run(["git", "-C", str(tmp_path), "rev-parse", "HEAD"], check=True, capture_output=True,
                              text=True, timeout=60).stdout.strip()

    _git(tmp_path, "init", "-q")
    before, fix = deploy("before"), deploy("the fix")
    _switch(root, monkeypatch, "ace-ai", commit=before)
    monkeypatch.setattr(stub_mod, "ROOT", tmp_path)
    _deployed(monkeypatch, now=fix, before=before)
    loop_host._CONTAINS.clear()
    assert loop_host.fit_hosts("do it") == {"ace-ai"}
    (root / "state" / loop_host.FLOOR_FILE).write_text(fix, encoding="utf-8")
    assert loop_host.fit_hosts("do it") == frozenset()
    # Prism 3819154a5c88: every host of that table is a deploy behind, so a floor nothing proves leaves none of them
    (root / "state" / loop_host.FLOOR_FILE).write_text("c" * 40, encoding="utf-8")
    assert loop_host.fit_hosts("do it") == frozenset()


def test_an_answer_git_could_not_give_is_asked_again(root, monkeypatch, tmp_path):
    """Prism a76ad4da8cd9: one failed git call was kept, and hosts below the floor stayed in for the process's life."""
    floor, commit, says = "a" * 40, "b" * 40, [None, False]
    monkeypatch.setattr(loop_host, "_contains", lambda *a: says.pop(0))
    clock = [1000.0]
    monkeypatch.setattr(loop_host.time, "monotonic", lambda: clock[0])
    loop_host._CONTAINS.clear()
    assert loop_host._has_commit(commit, floor) is None and loop_host._has_commit(commit, floor) is None
    clock[0] += 61
    assert loop_host._has_commit(commit, floor) is False and loop_host._has_commit(commit, floor) is False
    assert says == []
