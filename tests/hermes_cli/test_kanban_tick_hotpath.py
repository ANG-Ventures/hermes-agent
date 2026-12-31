"""Per-tick cost guards for the in-gateway kanban dispatcher (card t_45a4bee2).

A 40 s py-spy of the Apollo gateway (2026-10-26) put 34 % of all GIL samples
in the dispatcher tick. Each test below pins one repeated cost that tick paid
on every pass, and each fails against the code before the fix:

1. two ``git`` forks per gated card's workspace per tick (gone: the gate reads wait rows, never a checkout);
2. a full YAML re-parse of the board-home ``config.yaml`` per knob read;
3. a ``ps -o stat=`` fork per live worker pid per tick (macOS);
4. a host-wide process walk + realpath per tick for the orphan sweep.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_dispatch as kbd


# --------------------------------------------------------------------------- 2


@pytest.fixture
def board_home(tmp_path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(home))
    if hasattr(kb, "_BOARD_HOME_CFG_CACHE"):
        kb._BOARD_HOME_CFG_CACHE.clear()
    return home


@pytest.fixture
def yaml_parses(monkeypatch: pytest.MonkeyPatch) -> list:
    # Config files are parsed in hermes_cli.config_backend, which takes the parser from utils per call.
    import utils

    calls: list = []
    real = utils.fast_safe_load

    def counting(path, *a, **k):
        calls.append(path)
        return real(path, *a, **k)

    monkeypatch.setattr(utils, "fast_safe_load", counting)
    return calls


def test_board_home_cfg_parses_an_unchanged_file_once(board_home, yaml_parses):
    (board_home / "config.yaml").write_text("kanban:\n  dispatch_interval_seconds: 60\n")
    for _ in range(50):
        section = kb._board_home_kanban_cfg()
        assert section == {"dispatch_interval_seconds": 60}
        section["dispatch_interval_seconds"] = 1  # callers may mutate their copy
    assert len(yaml_parses) == 1, f"board-home config.yaml parsed {len(yaml_parses)}x"


def test_board_home_cfg_sees_an_edit_on_the_next_call(board_home, yaml_parses):
    path = board_home / "config.yaml"
    path.write_text("kanban:\n  review_policy: all\n")
    assert kb._board_home_kanban_cfg() == {"review_policy": "all"}
    st = path.stat()
    path.write_text("kanban:\n  review_policy: none\n")
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))  # pin mtime: ctime/size still move
    assert kb._board_home_kanban_cfg() == {"review_policy": "none"}


def test_board_home_cfg_missing_and_unparseable(board_home):
    assert kb._board_home_kanban_cfg() == {}
    (board_home / "config.yaml").write_text("kanban: [unclosed\n")
    with pytest.raises(Exception):
        kb._board_home_kanban_cfg()
    (board_home / "config.yaml").write_text("kanban:\n  x: ${TICK_HOTPATH_VAR}\n")
    os.environ["TICK_HOTPATH_VAR"] = "a"
    try:
        assert kb._board_home_kanban_cfg() == {"x": "a"}
        os.environ["TICK_HOTPATH_VAR"] = "b"  # env expansion is per call, not cached
        assert kb._board_home_kanban_cfg() == {"x": "b"}
    finally:
        os.environ.pop("TICK_HOTPATH_VAR", None)


@pytest.mark.parametrize("text", [
    None, "", "- a list\n", "model: x/y\n", "kanban:\n", "kanban: scalar\n", "kanban: [1, 2]\n",
    "kanban:\n  a: ${TICK_HOTPATH_VAR}\n  deep: {b: [1, {c: 2}]}\nmodel: {default: m}\nplugins: [p, q]\n",
])
@pytest.mark.parametrize("managed", [{}, {"kanban": {"a": "pinned", "deep": {"d": 3}}, "model": "m/n"}])
def test_board_home_cfg_equals_the_section_of_a_whole_file_read(board_home, monkeypatch, text, managed):
    """t_e4afdfa2: only the ``kanban`` section is copied; the caller gets what a copy of the whole file gave."""
    from hermes_cli import managed_scope
    from hermes_cli.config import _expand_env_vars

    monkeypatch.setenv("TICK_HOTPATH_VAR", "v")
    monkeypatch.setattr(managed_scope, "load_managed_config", lambda **_k: managed)
    path = board_home / "config.yaml"
    if text is not None:
        path.write_text(text)
    whole = managed_scope.apply_managed_overlay(_expand_env_vars(kb._board_home_config_raw(path))).get("kanban")
    expected = whole if isinstance(whole, dict) else {}
    for _ in range(3):  # the first read parses, the others come from the cache
        got = kb._board_home_kanban_cfg()
        assert got == expected
        got.setdefault("deep", {})["changed"] = "by a caller"
    assert kb._board_home_kanban_cfg() == expected


def test_a_cached_board_home_cfg_read_copies_only_the_kanban_section(board_home, monkeypatch):
    import copy

    (board_home / "config.yaml").write_text("kanban: {a: 1}\nplugins: {big: [1, 2, 3]}\n")
    kb._board_home_kanban_cfg()
    real, copied = copy.deepcopy, []
    monkeypatch.setattr(copy, "deepcopy", lambda value, *a: (copied.append(value), real(value, *a))[1])
    assert kb._board_home_kanban_cfg() == {"a": 1}
    assert {"kanban": {"a": 1}} in copied and not any("plugins" in value for value in copied if isinstance(value, dict))


def test_a_tick_reads_the_pool_once_for_every_footprint(board_home, monkeypatch):
    """t_e4afdfa2: a tick measures each run that ended since the last one; the pool is the same for all of them."""
    from types import SimpleNamespace

    from hermes_cli import kanban_headroom as kh
    from hermes_cli import kanban_tick_steps as kts
    from hermes_cli import kanban_worker_pool as kwp
    from terminal_backends import ssh

    reads: list = []
    hosts = [SimpleNamespace(name="h", target="w@h", ssh_port=22, ssh_identity=None)]

    def read_pool(fleet, *, kanban_cfg):
        reads.append(fleet)
        return SimpleNamespace(pool_hosts=tuple(hosts))

    monkeypatch.setattr(kwp, "read_pool", read_pool)
    monkeypatch.setattr(ssh, "control_sockets", lambda _path: [])

    def argv(run_id):
        return kh._footprint_argv(None, {"host": "h", "target": "w@h", "port": 22, "run_id": run_id}, "s", "cmd", {})

    outside = argv(1)
    assert len(reads) == 1
    with kts.scope():
        assert [argv(i) for i in range(5)] == [outside] * 5
    assert len(reads) == 2
    hosts.clear()  # the next tick sees a changed pool
    with kts.scope(), pytest.raises(RuntimeError, match="not a pool login"):
        argv(1)


# --------------------------------------------------------------------------- 3


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX zombies")
def test_pid_alive_spawns_no_subprocess_per_pid(monkeypatch: pytest.MonkeyPatch):
    kids = [subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
            for _ in range(4)]
    try:
        spawned: list = []
        real_run = subprocess.run

        def counting_run(argv, *a, **k):
            spawned.append(list(argv))
            return real_run(argv, *a, **k)

        monkeypatch.setattr(kbd.subprocess, "run", counting_run)
        for _ in range(3):
            assert all(kbd._pid_alive(k.pid) for k in kids)
        assert spawned == [], f"_pid_alive forked per pid: {spawned[:3]}"
    finally:
        for k in kids:
            k.kill()
            k.wait()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX zombies")
def test_pid_alive_reports_dead_zombie_and_unknown_pids():
    pid = os.fork()  # windows-footgun: ok (POSIX-only test)
    if pid == 0:
        os._exit(0)
    try:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and kb.psutil.Process(pid).status() != kb.psutil.STATUS_ZOMBIE:
            time.sleep(0.02)
        assert kb.psutil.Process(pid).status() == kb.psutil.STATUS_ZOMBIE
        assert kbd._pid_alive(pid) is False, "an unreaped zombie child counted as alive"
    finally:
        os.waitpid(pid, 0)
    assert kbd._pid_alive(pid) is False
    assert kbd._pid_alive(os.getpid()) is True
    assert kbd._pid_alive(0) is False and kbd._pid_alive(None) is False


# --------------------------------------------------------------------------- 4


@pytest.fixture
def conn(tmp_path, monkeypatch: pytest.MonkeyPatch):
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
    if hasattr(kbd, "_ORPHAN_SWEEP_LAST"):
        kbd._ORPHAN_SWEEP_LAST.clear()
    with kb.connect() as c:
        yield c


def test_orphan_sweep_runs_once_per_window_per_board(conn, monkeypatch: pytest.MonkeyPatch):
    sweeps: list = []
    monkeypatch.setattr(kbd, "reap_worker_zombies", lambda: [])
    monkeypatch.setattr(kb, "reap_exited_worker_leftovers", lambda c, pids: [])
    monkeypatch.setattr(kb, "sweep_terminal_workspace_orphans",
                        lambda c, board=None: sweeps.append(board) or {})
    clock = [1000.0]
    monkeypatch.setattr(kbd, "_orphan_sweep_clock", lambda: clock[0], raising=False)

    kbd.dispatch_once(conn, spawn_fn=lambda *a, **k: None, board="default")
    clock[0] += 60
    kbd.dispatch_once(conn, spawn_fn=lambda *a, **k: None, board="default")
    assert sweeps == ["default"], f"orphan sweep ran {len(sweeps)}x inside one window"
    clock[0] += 300
    kbd.dispatch_once(conn, spawn_fn=lambda *a, **k: None, board="default")
    assert sweeps == ["default", "default"], "a tick past the window did not sweep again"
