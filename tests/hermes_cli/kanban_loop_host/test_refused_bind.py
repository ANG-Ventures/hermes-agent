"""A ported worktree card whose port host refused its loop (Prism dd82f445e06c).

The port bind kept the card on that host, where its loop cannot start, so it waited for a loop on the board's own host.
The bind now ends on a refusal too, on the proof a hand-over already asks for (the clone there is clean and pushed): the
card is a worktree card again and the next tick ports it to another host. A clone with work on it keeps the card there.
"""

from __future__ import annotations

import json
import shlex
import subprocess
from types import SimpleNamespace

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_loop_stub as stub_mod
from hermes_cli import kanban_survivor as ks
from hermes_cli import kanban_worktree_port as kwt

from tests.hermes_cli.test_kanban_loop_host import COMMIT, _held_dispatch, _switch
from tests.hermes_cli.test_kanban_pause_hold import _plan
from tests.hermes_cli.test_kanban_studio_deny_ported_reroute import _granted
from tests.hermes_cli.test_kanban_survivor_residue import git, make_repo

pytestmark = pytest.mark.platforms("linux", "macos")

SLUG = "ANG-Ventures/hermes-home"


@pytest.fixture
def ported(root, load1, monkeypatch, tmp_path):
    """A worktree card ported to ace-ai, which then refused its loop for the commit a stub would run there now. The
    start line holds, ci-box and ace-ai are both ready for loops and both hold the repo's mirror."""
    load1[0] = 90.0
    _switch(root, monkeypatch, "ci-box", "ace-ai")
    repo = tmp_path / "anchor"
    repo.mkdir()
    for args in (("init", "-q", "-b", "main"), ("remote", "add", "origin", f"https://github.com/{SLUG}.git")):
        subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)
    kwt._origin_cache.clear()
    kwt._probe_memo.clear()
    (root / "fleet").mkdir(exist_ok=True)
    (root / "fleet" / kwt.MIRRORS_FILE).write_text(json.dumps({"schema": 1, "repos": {
        SLUG: {"mirror": "/srv/ci/git-mirrors/hermes-home-mirror.git", "hosts": ["ci-box", "ace-ai"]}}}))
    cloned = []
    monkeypatch.setattr(kwt, "clone_on_host", lambda host, *a, **k: cloned.append(host.name))
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="wt", assignee="alpha", body="do it", workspace_kind="worktree",
                             workspace_path=str(repo))
        pool = str(root / "fleet-scratch" / "workspaces" / "default" / tid)
        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET workspace_kind='scratch', workspace_path=?, branch_name=? WHERE id=?",
                         (pool, f"wt/{tid}", tid))
            kb._append_event(conn, tid, kwt.PORTED_EVENT, {
                "host": "ace-ai", "repo": SLUG, "mirror": "/srv/ci/git-mirrors/hermes-home-mirror.git",
                "branch": f"wt/{tid}", "workspace": pool, "declared_kind": "worktree", "declared_path": str(repo)})
            kb._append_event(conn, tid, stub_mod.REFUSED, {"host": "ace-ai", "commit": COMMIT, "rc": 96})
        yield conn, tid, pool, str(repo), cloned


def _row(conn, tid):
    return tuple(conn.execute("SELECT workspace_kind, workspace_path FROM tasks WHERE id=?", (tid,)).fetchone())


def test_a_clean_clone_on_the_host_that_refused_lets_the_card_go_to_another_host(ported, monkeypatch):
    conn, tid, pool, repo, cloned = ported
    asked = []
    monkeypatch.setattr(kwt, "probe_clone", lambda host, path, runner=None, within=None: asked.append((host.name, path, within)) or (True, "abc123"))
    res, spawned = _held_dispatch(conn, _plan(), spawn_limit=0)
    assert asked == [("ace-ai", pool, f"wt/{tid}")]
    assert res.placement_waits.get(tid) is None and spawned == [(tid, True)] and res.placed == [(tid, "ci-box")]
    assert cloned == ["ci-box"] and kwt.ported_host(conn, tid, _row(conn, tid)[1]) == "ci-box"
    handed = json.loads(conn.execute("SELECT payload FROM task_events WHERE task_id=? AND kind=?",
                                     (tid, kwt.HANDOVER_EVENT)).fetchone()[0])
    assert (handed["from_host"], handed["workspace"], handed["path"], handed["head"], handed["missing"],
            handed["refused"]) == ("ace-ai", pool, repo, "abc123", [], True)


def test_a_clone_with_work_on_it_keeps_the_card_on_the_host_that_refused(ported, monkeypatch):
    conn, tid, pool, _repo, cloned = ported
    monkeypatch.setattr(kwt, "probe_clone", lambda host, path, runner=None, within=None: (False, "local commits not on any remote"))
    res, spawned = _held_dispatch(conn, _plan(), spawn_limit=0)
    wait = res.placement_waits[tid]
    assert wait.startswith(f"port_stranded:ace-ai ({pool}: local commits not on any remote; ace-ai refused the "
                           "card's worker loop."), wait
    assert spawned == [] and cloned == [] and _row(conn, tid) == ("scratch", pool)
    assert kwt.ported_host(conn, tid, pool) == "ace-ai"


def test_a_refusal_for_an_older_commit_or_by_another_host_keeps_the_bind(ported, monkeypatch):
    """Only a refusal that still stands, by the host the clone is on, ends the bind."""
    conn, tid, pool, _repo, _cloned = ported
    asked = []
    monkeypatch.setattr(kwt, "probe_clone", lambda host, path, runner=None, within=None: asked.append(host.name) or (True, "abc123"))
    with kb.write_txn(conn):
        conn.execute("UPDATE task_events SET payload=? WHERE task_id=? AND kind=?",
                     (json.dumps({"host": "ci-box", "commit": COMMIT, "rc": 96}), tid, stub_mod.REFUSED))
        kb._append_event(conn, tid, stub_mod.REFUSED, {"host": "ace-ai", "commit": "b" * 40, "rc": 96})
    _held_dispatch(conn, _plan(), spawn_limit=0, dry_run=True)
    assert asked == [] and _row(conn, tid) == ("scratch", pool) and kwt.ported_host(conn, tid, pool) == "ace-ai"


def test_a_card_no_other_host_can_run_the_loop_of_keeps_its_bind(ported, monkeypatch):
    """Prism 1f64b92b5ae9: handed over with no other loop host, the card was ported back to the host that refused it."""
    conn, tid, pool, _repo, cloned = ported
    asked = []
    monkeypatch.setattr(kwt, "probe_clone", lambda host, path, runner=None, within=None: asked.append(host.name) or (True, "abc123"))
    with kb.write_txn(conn):
        kb._append_event(conn, tid, stub_mod.REFUSED, {"host": "ci-box", "commit": COMMIT, "rc": 96})
    _held_dispatch(conn, _plan(), spawn_limit=0)
    assert asked == [] and cloned == [] and _row(conn, tid) == ("scratch", pool)
    assert kwt.ported_host(conn, tid, pool) == "ace-ai"


@pytest.mark.parametrize("pushed_to, proven", [(None, True), ("wt/t_1", True), ("topic", False)])
def test_a_head_the_next_clone_would_not_start_from_is_no_proof(tmp_path, monkeypatch, pushed_to, proven):
    """Prism 1af6474ce9e7: the head was pushed to another branch only. The proof passed, the card was ported again from
    origin's card branch or trunk, and its next run started without those commits."""
    _granted(monkeypatch)
    g = "G=('https://github.com/',"                     # the proof takes GitHub remotes only: also this bare one
    monkeypatch.setattr(ks, "_REMOTE_PROOF", ks._REMOTE_PROOF.replace(g, g + repr(str(tmp_path) + "/") + ","))
    ws = tmp_path / "ws"
    make_repo(ws, tmp_path / "origin.git")
    git(ws, "remote", "set-head", "origin", "main")
    git(ws, "checkout", "-q", "-b", "wt/t_1")
    if pushed_to:
        (ws / "code.py").write_text("value = 2\n")
        git(ws, "commit", "-qam", "work")
        git(ws, "push", "-q", "origin", f"HEAD:{pushed_to}")
    head = git(ws, "rev-parse", "HEAD")

    def here(argv, **kw):
        kw.pop("env")
        return subprocess.run(["sh", "-c", argv[-1]], **kw)

    host = SimpleNamespace(name="ace-ai", target="unused", ssh_port=22)
    assert kwt.probe_clone(host, str(ws), here) == (True, head)
    assert kwt.probe_clone(host, str(ws), here, within="wt/t_1") == ((True, head) if proven else (False, kwt.NOT_ON_BRANCH))
    assert kwt.probe_clone(host, str(tmp_path / "gone"), here, within="wt/t_1") == (True, "")
