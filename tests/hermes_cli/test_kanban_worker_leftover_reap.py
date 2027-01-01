"""Servers a worker leaves behind are reaped on worker exit and by the
terminal-workspace orphan sweep (t_446b6b99).

2026-10-01: four listeners (two caddy, a preview server, a bridge) with ppid 1
and cwd in a DONE card's workspace were still running 3 h 42 m to 2 d 7 h
after their cards closed. The crash-path session reap only looks at
``running`` cards, so a worker that completes its card and exits left every
server it had started.

Every process signalled here is one the test started.
"""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import kanban_orphan_scan as scan

pytestmark = [
    pytest.mark.skipif(
        not hasattr(os, "getsid") or not hasattr(os, "killpg"), reason="POSIX sessions only",
    ),
    # Leftovers are reparented to init by construction; they are still only
    # processes this test started.
    pytest.mark.live_system_guard_bypass,
]

# Fake worker: starts a TCP listener in its own process group (as a
# `caddy run &` from a shell tool would be), prints its pid and port, then
# exits once the test says the card is complete.
_WORKER = (
    "import os, subprocess, sys\n"
    "srv = ('import socket,sys,time\\n'\n"
    "       's=socket.socket(); s.bind((\"127.0.0.1\",0)); s.listen()\\n'\n"
    "       'print(s.getsockname()[1], flush=True)\\n'\n"
    "       'time.sleep(300)\\n')\n"
    "p = subprocess.Popen([sys.executable, '-c', srv], stdout=subprocess.PIPE,\n"
    "                     text=True, preexec_fn=os.setpgrp)\n"
    "port = p.stdout.readline().strip()\n"
    "print(p.pid, port, flush=True)\n"
    "sys.stdin.readline()\n"
    "os._exit(0)\n"
)

# Detached orphan: double-forks so the grandchild is reparented to init,
# with cwd inside the given workspace dir and stdio detached.
_ORPHAN = (
    "import os, sys, time\n"
    "r, w = os.pipe()\n"
    "if os.fork():  # windows-footgun: ok (POSIX-only test, module skipif)\n"
    "    os.close(w); print(os.read(r, 32).decode().strip(), flush=True); os._exit(0)\n"
    "os.setsid()  # windows-footgun: ok (POSIX-only test)\n"
    "if os.fork():  # windows-footgun: ok (POSIX-only test, module skipif)\n"
    "    os._exit(0)\n"
    "os.chdir(sys.argv[1])\n"
    "n = os.open(os.devnull, os.O_RDWR)\n"
    "os.dup2(n, 0); os.dup2(n, 1); os.dup2(n, 2)\n"
    "os.write(w, (str(os.getpid()) + '\\n').encode())\n"
    "time.sleep(300)\n"
)


@pytest.fixture
def conn(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(home))
    monkeypatch.delenv("HERMES_KANBAN_BOARD", raising=False)
    monkeypatch.delenv("HERMES_KANBAN_DB", raising=False)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    db_path = kb.kanban_db_path(board="default")
    kb._INITIALIZED_PATHS.discard(str(db_path.resolve()))
    kb.init_db()
    with kb.connect() as c:
        yield c
    for pid in _STARTED:
        try:
            os.kill(pid, 9)
        except OSError:
            pass
    _STARTED.clear()


_STARTED: list[int] = []


@pytest.fixture
def own_processes_only(monkeypatch):
    """The sweep scans every process on the host; scope it to the ones this test started.

    A real init-parented process of the same uid (a pool host: one with its cwd under
    ``~/.hermes/var``) otherwise reaches ``realpath`` of a real-home path, and its
    outcome depends on the host instead of the test.
    """
    real = kb.psutil.process_iter
    monkeypatch.setattr(kb.psutil, "process_iter",
                        lambda *a, **k: (p for p in real(*a, **k) if p.pid in _STARTED))


def _gone(pid: int, timeout: float = 15.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not kb._pid_alive(pid):
            return True
        time.sleep(0.1)
    return False


def _listening(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=1):
            return True
    except OSError:
        return False


def test_completed_worker_listener_is_reaped_on_exit(conn):
    tid = kb.create_task(conn, title="card", assignee="worker")
    task = kb.claim_task(conn, tid)
    assert task is not None
    spawned_at = time.time()
    # Spawned exactly as _default_spawn does: own session, retained handle,
    # identity registered.
    worker = subprocess.Popen(
        [sys.executable, "-c", _WORKER], stdin=subprocess.PIPE,
        stdout=subprocess.PIPE, text=True, encoding="utf-8", start_new_session=True,
    )
    with kb._worker_processes_lock:
        kb._worker_processes[worker.pid] = worker
    kb._register_worker_identity(worker.pid, tid, task.current_run_id, spawned_at)
    assert kbd._set_worker_pid(conn, tid, worker.pid)
    srv_pid, port = (int(x) for x in worker.stdout.readline().split())
    _STARTED.append(srv_pid)
    assert _listening(port)

    assert kb.complete_task(conn, tid, summary="done", metadata={"tests_run": 1},
                            expected_run_id=task.current_run_id)
    worker.stdin.write("go\n")
    worker.stdin.flush()
    deadline = time.monotonic() + 10
    exited: list[int] = []
    while time.monotonic() < deadline and worker.pid not in exited:
        exited += kbd.reap_worker_zombies()
        time.sleep(0.05)
    assert worker.pid in exited
    assert kb._pid_alive(srv_pid), "listener died with its worker; test proves nothing"

    assert kb.reap_exited_worker_leftovers(conn, exited, grace=2.0) == [tid]
    assert _gone(srv_pid), "listener outlived its completed worker"
    assert not _listening(port)
    kinds = [r["kind"] for r in conn.execute(
        "SELECT kind FROM task_events WHERE task_id = ?", (tid,))]
    assert "worker_leftovers_reaped" in kinds
    # identity is consumed: a second pass is a no-op
    assert kb.reap_exited_worker_leftovers(conn, exited) == []


def _spawn_orphan(cwd: Path) -> int:
    out = subprocess.run([sys.executable, "-c", _ORPHAN, str(cwd)],
                         capture_output=True, text=True, encoding="utf-8",
                         timeout=30, check=True).stdout
    pid = int(out.strip())
    _STARTED.append(pid)
    deadline = time.monotonic() + 5
    proc = kb.psutil.Process(pid)
    while time.monotonic() < deadline and not kb._init_parented(proc, proc.ppid()):
        time.sleep(0.05)
    assert kb._init_parented(proc, proc.ppid())
    return pid


def test_orphan_sweep_reaps_terminal_card_only(conn, tmp_path, own_processes_only):
    root = tmp_path / "ws"
    done_id = kb.create_task(conn, title="done card", assignee="worker")
    run_id = kb.create_task(conn, title="running card", assignee="worker")
    assert kb.claim_task(conn, done_id) is not None
    assert kb.complete_task(conn, done_id, summary="done")
    assert kb.claim_task(conn, run_id) is not None
    (root / done_id / "sub").mkdir(parents=True)
    (root / run_id).mkdir(parents=True)

    done_orphan = _spawn_orphan(root / done_id / "sub")
    live_orphan = _spawn_orphan(root / run_id)

    # Inside the post-terminal grace window nothing is touched.
    assert kb.sweep_terminal_workspace_orphans(conn, root=root, notify=False) == {}
    assert kb._pid_alive(done_orphan)

    reaped = kb.sweep_terminal_workspace_orphans(
        conn, root=root, grace=2.0, min_terminal_age=0, notify=False,
    )
    assert list(reaped) == [done_id]
    assert [i["pid"] for i in reaped[done_id]] == [done_orphan]
    assert _gone(done_orphan), "orphan in a DONE card's workspace survived the sweep"
    assert kb._pid_alive(live_orphan), "orphan of a RUNNING card was reaped"
    kinds = [r["kind"] for r in conn.execute(
        "SELECT kind FROM task_events WHERE task_id = ?", (done_id,))]
    assert "orphans_reaped" in kinds
    # Nothing left to reap: the sweep is silent.
    assert kb.sweep_terminal_workspace_orphans(
        conn, root=root, min_terminal_age=0, notify=False) == {}


def test_orphan_sweep_sends_one_logs_line_only_when_it_reaped(conn, tmp_path, monkeypatch, own_processes_only):
    sent: list[str] = []
    monkeypatch.setattr(kb, "_notify_orphan_sweep", lambda board, reaped: sent.append(reaped))
    root = tmp_path / "ws"
    tid = kb.create_task(conn, title="done card", assignee="worker")
    claimed = kb.claim_task(conn, tid)
    assert claimed is not None
    assert kb.complete_task(conn, tid, summary="done", metadata={"tests_run": 1},
                            expected_run_id=claimed.current_run_id)
    (root / tid).mkdir(parents=True)
    assert kb.sweep_terminal_workspace_orphans(conn, root=root, min_terminal_age=0) == {}
    assert sent == []
    a = _spawn_orphan(root / tid)
    b = _spawn_orphan(root / tid)
    kb.sweep_terminal_workspace_orphans(conn, root=root, grace=2.0, min_terminal_age=0)
    assert len(sent) == 1 and sorted(i["pid"] for i in sent[0][tid]) == sorted([a, b])
    assert _gone(a) and _gone(b)


def test_dispatch_tick_runs_both_reaps(conn, monkeypatch):
    calls: dict = {}
    monkeypatch.setattr(kbd, "reap_worker_zombies", lambda: [4242])
    monkeypatch.setattr(kb, "reap_exited_worker_leftovers",
                        lambda c, pids: calls.setdefault("exit", list(pids)) and ["t_x"])
    monkeypatch.setattr(kb, "sweep_terminal_workspace_orphans",
                        lambda c, board=None: calls.setdefault("sweep", board) or {})
    res = kbd.dispatch_once(conn, spawn_fn=lambda *a, **k: None, board="default")
    assert calls["exit"] == [4242]
    assert calls["sweep"] == "default"
    assert res.worker_leftovers_reaped == ["t_x"]
    calls.clear()
    kbd.dispatch_once(conn, spawn_fn=lambda *a, **k: None, dry_run=True)
    assert calls == {}, "a dry run must not signal anything"


def test_dispatch_tick_finishes_when_an_orphan_cwd_probe_hangs(conn, tmp_path, monkeypatch,
                                                               own_processes_only):
    """A cwd on a dead NFS mount blocks psutil's cwd() with the GIL held (Studio
    2026-11-03, t_68bd4f4a): the tick skips that pid and still reaps the rest."""
    import functools

    import hermes_proc_cwd

    ws = kb.workspaces_root("default", stale_pin_ok=True)
    done_id = kb.create_task(conn, title="done card", assignee="worker")
    assert kb.claim_task(conn, done_id) is not None
    assert kb.complete_task(conn, done_id, summary="done")
    (ws / done_id).mkdir(parents=True)
    (tmp_path / "nfs").mkdir()
    hung = _spawn_orphan(tmp_path / "nfs")
    done_orphan = _spawn_orphan(ws / done_id)
    # Stand-in for the dead mount: the probe child's cwd() of one pid never returns.
    monkeypatch.setenv("T68_HUNG_PID", str(hung))
    monkeypatch.setattr(hermes_proc_cwd, "_PROBE_CHILD", (
        "import os, time, psutil\n"
        "_real = psutil.Process.cwd\n"
        "def _cwd(self):\n"
        "    if self.pid == int(os.environ['T68_HUNG_PID']):\n"
        "        time.sleep(600)\n"
        "    return _real(self)\n"
        "psutil.Process.cwd = _cwd\n"
    ) + hermes_proc_cwd._PROBE_CHILD)
    real_cwd = kb.psutil.Process.cwd
    # The dispatcher itself must never read that cwd: here it would block for 60 s.
    monkeypatch.setattr(kb.psutil.Process, "cwd",
                        lambda self: time.sleep(60) if self.pid == hung else real_cwd(self))
    monkeypatch.setattr(kb, "sweep_terminal_workspace_orphans", functools.partial(
        kb.sweep_terminal_workspace_orphans, min_terminal_age=0, grace=2.0, notify=False))
    kbd._ORPHAN_SWEEP_LAST.clear()

    started = time.monotonic()
    res = kbd.dispatch_once(conn, spawn_fn=lambda *a, **k: None, board="default")
    elapsed = time.monotonic() - started

    assert elapsed < 30, f"dispatcher tick held {elapsed:.1f}s behind one hung cwd probe"
    assert [i["pid"] for i in res.orphans_reaped.get(done_id, [])] == [done_orphan]
    assert _gone(done_orphan)
    assert kb._pid_alive(hung), "the orphan with the unreadable cwd must be skipped, not killed"


# --- one process walk for every board's sweep (t_281d31ff) ---


@pytest.fixture
def walks(monkeypatch):
    """Count the walks over a process table that holds only what this test started."""
    real, seen = kb.psutil.process_iter, []

    def process_iter(*a, **k):
        seen.append(1)
        return (p for p in real(*a, **k) if p.pid in _STARTED)

    monkeypatch.setattr(kb.psutil, "process_iter", process_iter)
    monkeypatch.setattr(scan, "_last", None)
    return seen


def _sweep_all_boards(slugs):
    kbd._ORPHAN_SWEEP_LAST.clear()
    kbd._ORPHAN_SWEEP_JOBS.clear()
    for slug in slugs:
        kbd._orphan_sweep_off_tick(slug)
    return {slug: fut.result(timeout=60) for (_home, slug), fut in list(kbd._ORPHAN_SWEEP_JOBS.items())}


def _done_card(conn):
    tid = kb.create_task(conn, title="done card", assignee="worker")
    assert kb.claim_task(conn, tid) is not None
    assert kb.complete_task(conn, tid, summary="done")
    return tid


@pytest.mark.parametrize("switch, expected", [(None, 1), ("true", 1), ("false", 4)])
def test_boards_due_together_share_one_process_walk(conn, tmp_path, walks, switch, expected):
    if switch is not None:
        (tmp_path / ".hermes" / "config.yaml").write_text(f"kanban:\n  orphan_sweep_shared_scan: {switch}\n")
    slugs = ["default", "b-one", "b-two", "b-three"]
    for slug in slugs[1:]:
        kb.create_board(slug)
    assert _sweep_all_boards(slugs) == {slug: {} for slug in slugs}
    assert len(walks) == expected


def test_a_shared_walk_expires_before_the_next_round(conn, walks, monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(scan, "_clock", lambda: now[0])
    with scan.shared({}):
        scan.orphans()
        now[0] += scan.SHARE_SECONDS - 1
        scan.orphans()
        assert len(walks) == 1
        now[0] += 1
        scan.orphans()
    assert len(walks) == 2
    assert scan.SHARE_SECONDS < kbd.ORPHAN_SWEEP_INTERVAL_SECONDS


def test_a_process_that_left_the_workspace_after_the_shared_walk_is_not_reaped(conn, tmp_path, walks):
    root = tmp_path / "ws"
    tid = _done_card(conn)
    (root / tid).mkdir(parents=True)
    stays, leaves = _spawn_orphan(root / tid), _spawn_orphan(root / tid)
    with scan.shared({}):
        walked = scan.orphans()
        assert sorted(o.proc.pid for o in walked) == sorted([stays, leaves])
        # `leaves` has moved on since: what the walk saw is out of date for it.
        scan._last = (scan._clock(), [o._replace(cwd=str(tmp_path / "elsewhere")) if o.proc.pid == leaves else o
                                      for o in walked])
        reaped = kb.sweep_terminal_workspace_orphans(conn, root=root, grace=2.0, min_terminal_age=0, notify=False)
    assert [i["pid"] for i in reaped[tid]] == [stays]
    assert _gone(stays)
    assert kb._pid_alive(leaves)


def test_a_process_that_changed_since_the_shared_walk_is_not_reaped(conn, tmp_path, walks):
    """t_e4afdfa2: a shared walk is up to SHARE_SECONDS old; its pid may be another process by now, or have
    a parent, or run as another user."""
    class Reused(kb.psutil.Process):
        def is_running(self):  # what psutil answers when the pid's start time changed
            return False

    class OtherUser(kb.psutil.Process):
        def uids(self):  # it dropped its privileges: same pid and start time, no longer ours
            return SimpleNamespace(real=os.getuid() + 1)

    root = tmp_path / "ws"
    tid = _done_card(conn)
    (root / tid).mkdir(parents=True)
    reused, other = _spawn_orphan(root / tid), _spawn_orphan(root / tid)
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], cwd=root / tid)
    try:
        cwd = os.path.realpath(root / tid)
        with scan.shared({}):
            scan._last = (scan._clock(), [scan.Orphan(Reused(reused), cwd, cwd),
                                          scan.Orphan(OtherUser(other), cwd, cwd),
                                          scan.Orphan(kb.psutil.Process(child.pid), cwd, cwd)])
            assert kb.sweep_terminal_workspace_orphans(conn, root=root, grace=2.0, min_terminal_age=0,
                                                       notify=False) == {}
        assert kb._pid_alive(reused) and kb._pid_alive(other) and child.poll() is None
    finally:
        child.kill()
        child.wait()


def test_a_card_reopened_during_the_recheck_keeps_its_process(conn, tmp_path, walks, monkeypatch):
    root = tmp_path / "ws"
    tid = _done_card(conn)
    (root / tid).mkdir(parents=True)
    pid = _spawn_orphan(root / tid)
    confirm = scan.confirm

    def reopen_meanwhile(found):
        same = confirm(found)
        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET status = 'ready' WHERE id = ?", (tid,))
        return same

    monkeypatch.setattr(scan, "confirm", reopen_meanwhile)
    with scan.shared({}):
        assert kb.sweep_terminal_workspace_orphans(conn, root=root, grace=2.0, min_terminal_age=0, notify=False) == {}
    assert kb._pid_alive(pid)


def test_a_directory_that_cannot_be_resolved_costs_the_walk_only_that_process(tmp_path, monkeypatch):
    """Prism 8ca129328cd1: the cwd was read, and looking its path up hangs (a dead mount). The walk holds the lock of
    every board's sweep, so the lookup belongs in the probe child."""
    import hermes_proc_cwd

    dirs = [tmp_path / name for name in ("before", "dead-mount", "after")]
    for d in dirs:
        d.mkdir()
    dead, real = os.path.realpath(dirs[1]), os.path.realpath

    def realpath(path, *args, **kwargs):
        assert str(path) != dead, "the walk looked the path up in its own process"
        return real(path, *args, **kwargs)

    procs = [subprocess.Popen([sys.executable, "-c", "import time; time.sleep(300)"], cwd=d) for d in dirs]
    monkeypatch.setenv("T_DEAD_PATH", dead)
    monkeypatch.setattr(hermes_proc_cwd, "_PROBE_CHILD", (
        "import os, time\n"
        "_real = os.path.realpath\n"
        "os.path.realpath = lambda p: time.sleep(600) if p == os.environ['T_DEAD_PATH'] else _real(p)\n"
    ) + hermes_proc_cwd._PROBE_CHILD)
    monkeypatch.setattr(kb.psutil, "process_iter", lambda *a, **k: iter(
        [SimpleNamespace(pid=p.pid, info={"pid": p.pid, "ppid": 1, "uids": SimpleNamespace(real=os.getuid())})
         for p in procs]))
    monkeypatch.setattr(scan, "_last", None)
    monkeypatch.setattr(os.path, "realpath", realpath)
    try:
        started = time.monotonic()
        with scan.shared({}):
            found = scan.orphans()
        assert time.monotonic() - started < 30
        assert [(o.proc.pid, o.real_cwd) for o in found] == [
            (procs[0].pid, real(dirs[0])), (procs[2].pid, real(dirs[2]))]
    finally:
        for p in procs:
            p.kill()
            p.wait()
