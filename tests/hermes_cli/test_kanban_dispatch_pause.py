"""Dispatcher-only pause (t_86945556): ``hermes kanban dispatch-pause`` / ``dispatch-resume``.

The marker ``<kanban_home()>/state/kanban-dispatch-pause.json`` holds new placement only: the gateway's per-tick gate
``_kanban_dispatch_allowed`` reads it, the cron tick and the ESTOP do not.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
from pathlib import Path

import pytest

from hermes_cli import kanban_dispatch_pause as kdp


@pytest.fixture
def home(tmp_path, monkeypatch):
    root = tmp_path / ".hermes"
    root.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(root))
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(root))
    monkeypatch.setattr(kdp, "_logged_key", None)
    monkeypatch.setattr(kdp, "_page_inflight", False)
    monkeypatch.setattr(kdp, "_page_last", None)
    monkeypatch.setattr(kdp, "_page_thread", None)
    monkeypatch.setattr(kdp, "_paged_key", None)
    yield root
    _join_page()


def _join_page():
    if kdp._page_thread is not None:
        kdp._page_thread.join(timeout=10)


def _check(log, now):
    """check() then wait for any page thread it started, so the send is observable."""
    r = kdp.check(log, now=now)
    _join_page()
    return r


@pytest.fixture
def pages(monkeypatch):
    sent = []
    monkeypatch.setattr(kdp, "_page", lambda body: sent.append(body) or True)
    return sent


def test_marker_round_trip_and_gate(home):
    from gateway.kanban_watchers_common import _kanban_dispatch_allowed

    assert kdp.is_paused() is False and _kanban_dispatch_allowed() is True
    path = kdp.engage("decoy trip", "apollo", now=1000.0)
    assert path == home / "state" / "kanban-dispatch-pause.json"
    assert json.loads(path.read_text()) == {"by": "apollo", "reason": "decoy trip", "engaged_at": 1000.0}
    assert _kanban_dispatch_allowed() is False
    assert kdp.disengage() is True
    assert _kanban_dispatch_allowed() is True, "removing the marker resumes on the next gate read"
    assert kdp.disengage() is False


def test_corrupt_marker_still_pauses(home):
    (home / "state").mkdir()
    (home / "state" / "kanban-dispatch-pause.json").write_text("")
    assert kdp.check(logging.getLogger("t")) is True
    st = kdp.get_state()
    assert st["by"] is None and isinstance(st["engaged_at"], float)


def test_malformed_marker_banner_says_unreadable(home):
    (home / "state").mkdir()
    path = home / "state" / "kanban-dispatch-pause.json"
    path.write_text("{not json", encoding="utf-8")
    line = kdp.status_line()
    assert "unreadable" in line and str(path) in line and "still holds" in line, line
    assert "by ?" not in line and "no reason recorded" not in line
    assert kdp.get_state()["unreadable"] is True
    kdp.engage("r", "apollo")
    assert kdp.get_state()["unreadable"] is False and "unreadable" not in kdp.status_line()


def test_stale_after_is_24_hours():
    assert kdp.STALE_AFTER_S == 24 * 3600


def test_dispatch_pause_does_not_engage_the_estop(home):
    from agent import estop

    kdp.engage("x", "apollo")
    assert estop.is_engaged() is False


def test_cron_tick_runs_while_dispatch_paused(home, monkeypatch):
    from cron import scheduler

    calls = []
    monkeypatch.setattr(scheduler, "get_due_jobs", lambda: calls.append(1) or [])
    kdp.engage("x", "apollo")
    scheduler.tick(verbose=False)
    assert calls == [1], "a dispatch-only pause must not stop cron ticks"


def test_stale_marker_pages_once_per_engagement(home, pages):
    log = logging.getLogger("t")
    kdp.engage("forgot", "apollo", now=1000.0)
    assert _check(log, now=1000.0 + kdp.STALE_AFTER_S - 1) is True
    assert pages == []
    assert _check(log, now=1000.0 + kdp.STALE_AFTER_S + 1) is True
    assert _check(log, now=1000.0 + kdp.STALE_AFTER_S + 2 * kdp.PAGE_RETRY_S) is True
    assert len(pages) == 1 and "forgot" in pages[0] and "dispatch-resume" in pages[0]
    kdp.engage("again", "apollo", now=5000.0)   # a new engagement re-arms the page
    assert _check(log, now=5000.0 + kdp.STALE_AFTER_S + 1) is True
    assert len(pages) == 2


def test_failed_page_backs_off_then_retries(home, monkeypatch):
    sent = []
    monkeypatch.setattr(kdp, "_page", lambda body: sent.append(body) and False)
    kdp.engage("forgot", "apollo", now=0.0)
    log = logging.getLogger("t")
    _check(log, now=kdp.STALE_AFTER_S + 1)
    _check(log, now=kdp.STALE_AFTER_S + 60)
    assert len(sent) == 1, "a failed page is not re-sent every tick"
    _check(log, now=kdp.STALE_AFTER_S + 1 + kdp.PAGE_RETRY_S)
    assert len(sent) == 2, "the latch is written only after a send went out, so it retries after the backoff"


def test_stale_page_never_blocks_the_gate(home, monkeypatch):
    """The gate runs on the gateway event loop: a slow or hung pager must not stall it."""
    import threading
    import time

    from gateway.kanban_watchers_common import _kanban_dispatch_allowed

    release = threading.Event()
    sent = []

    def _slow_failing_page(body):
        sent.append(body)
        release.wait(2.0)
        return False

    monkeypatch.setattr(kdp, "_page", _slow_failing_page)
    kdp.engage("forgot", "apollo", now=time.time() - kdp.STALE_AFTER_S - 60)
    try:
        for _ in range(2):
            t0 = time.monotonic()
            assert _kanban_dispatch_allowed() is False
            assert time.monotonic() - t0 < 0.2
    finally:
        release.set()
    _join_page()
    assert len(sent) == 1, "one send in flight at a time"


ROOT = Path(__file__).resolve().parents[2]


def _cli(home, *argv, extra_env=None):
    env = dict(os.environ, HERMES_HOME=str(home), HERMES_KANBAN_HOME=str(home), HOME=str(home.parent))
    for name in ("HERMES_KANBAN_DB", "HERMES_KANBAN_BOARD", "HERMES_KANBAN_TASK", "HERMES_KANBAN_WORKSPACE",
                 "HERMES_KANBAN_WORKSPACES_ROOT", "HERMES_SESSION_ID", "KANBAN_OPERATOR_TOKEN"):
        env.pop(name, None)
    env.update(extra_env or {})
    return subprocess.run([sys.executable, "-m", "hermes_cli.main", "kanban", *argv],
                          cwd=ROOT, capture_output=True, text=True, env=env, timeout=120)


def test_cli_pause_stats_resume(home):
    r = _cli(home, "--board", "default", "init")
    assert r.returncode == 0, r.stderr
    r = _cli(home, "dispatch-pause", "--reason", "containment c1: decoy:trip", "--by", "containment")
    assert r.returncode == 0, r.stderr
    assert "KANBAN DISPATCH PAUSED by containment" in r.stdout
    assert json.loads((home / "state" / "kanban-dispatch-pause.json").read_text())["by"] == "containment"
    r = _cli(home, "--board", "default", "stats")
    assert r.returncode == 0, r.stderr
    assert r.stdout.startswith("⏸️  KANBAN DISPATCH PAUSED by containment"), r.stdout
    r = _cli(home, "--board", "default", "stats", "--json")
    assert json.loads(r.stdout)["dispatch_pause"]["reason"] == "containment c1: decoy:trip"
    r = _cli(home, "dispatch-resume")
    assert r.returncode == 0 and "resumed" in r.stdout
    assert not (home / "state" / "kanban-dispatch-pause.json").exists()
    r = _cli(home, "--board", "default", "stats")
    assert "PAUSED" not in r.stdout
    assert json.loads(_cli(home, "--board", "default", "stats", "--json").stdout)["dispatch_pause"] is None


def test_cli_pause_requires_a_reason(home):
    r = _cli(home, "dispatch-pause")
    assert r.returncode != 0
    assert not (home / "state" / "kanban-dispatch-pause.json").exists()


def test_stat_error_holds(home, monkeypatch):
    def _denied(*_a, **_k):
        raise PermissionError(13, "denied")

    monkeypatch.setattr(kdp.os, "lstat", _denied)   # is_paused uses lstat (a dangling link holds, t_46862975)
    assert kdp.is_paused() is True, "an unreadable marker must hold, not read as absent (3.14 Path.exists)"
    assert kdp.check(logging.getLogger("t")) is True


def test_cli_pause_and_resume_work_with_a_broken_board_db(home):
    assert _cli(home, "--board", "default", "init").returncode == 0
    dbs = [p for p in home.rglob("kanban.db")]
    assert dbs, "init made no kanban.db"
    for db in dbs:
        db.write_bytes(b"not a sqlite database" * 64)
    r = _cli(home, "dispatch-pause", "--reason", "containment", "--by", "containment")
    assert r.returncode == 0, r.stderr
    assert (home / "state" / "kanban-dispatch-pause.json").exists()
    r = _cli(home, "dispatch-resume")
    assert r.returncode == 0, r.stderr
    assert not (home / "state" / "kanban-dispatch-pause.json").exists()


@pytest.mark.parametrize("verb", ["dispatch-pause", "dispatch-resume"])
def test_delegated_child_cannot_pause_or_resume(home, monkeypatch, verb):
    import argparse

    from agent import delegation_context
    from hermes_cli import kanban as kcli

    assert _cli(home, "--board", "default", "init").returncode == 0   # a real board, so only the fence can refuse
    monkeypatch.setattr(delegation_context, "kanban_path_is_fenced", lambda _p: True)
    if verb == "dispatch-resume":
        kdp.engage("x", "apollo")
    rc = kcli.kanban_command(argparse.Namespace(kanban_action=verb, reason="x", by=None))
    assert rc != 0
    assert (home / "state" / "kanban-dispatch-pause.json").exists() is (verb == "dispatch-resume")


# ---- t_46862975: hand-garbled markers and latches, and the two guards no test pinned ----

def _gate():
    from gateway.kanban_watchers_common import _kanban_dispatch_allowed
    return _kanban_dispatch_allowed()


def _write_marker(home, data: bytes):
    (home / "state").mkdir(exist_ok=True)
    path = home / "state" / "kanban-dispatch-pause.json"
    path.write_bytes(data)
    return path


@pytest.mark.parametrize("body", [
    b'{"by": "x", "reason": "r", "engaged_at": NaN}',
    b'{"by": "x", "reason": "r", "engaged_at": Infinity}',
    b'{"by": "x", "reason": "r", "engaged_at": -Infinity}',
    b'{"by": "x", "reason": "r", "engaged_at": 1e400}',
    b"[" * 200000,
    b"[" * 60000,                                  # under READ_CAP: json itself hits the recursion limit
    b'{"engaged_at": 1' + b"0" * 400 + b"}",       # an integer past float range
], ids=["nan", "inf", "-inf", "1e400", "deep-nesting", "deep-nesting-under-cap", "int-past-float"])
def test_garbled_marker_holds_and_banner_says_unreadable(home, pages, body):
    assert _cli(home, "--board", "default", "init").returncode == 0
    _write_marker(home, body)
    assert _gate() is False
    line = kdp.status_line()
    assert line is not None and "unreadable" in line, line
    r = _cli(home, "--board", "default", "stats")
    assert r.returncode == 0, r.stderr
    assert "unreadable" in r.stdout.splitlines()[0], r.stdout


def test_infinite_engaged_at_still_pages_by_mtime(home, pages):
    path = _write_marker(home, b'{"engaged_at": Infinity}')
    old = 1000.0
    os.utime(path, (old, old))
    assert _check(logging.getLogger("t"), now=old + kdp.STALE_AFTER_S + 1) is True
    assert len(pages) == 1


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="no FIFOs here")
def test_fifo_marker_holds_without_blocking(home):
    import threading

    (home / "state").mkdir()
    fifo = home / "state" / "kanban-dispatch-pause.json"
    os.mkfifo(fifo)
    out = []
    t = threading.Thread(target=lambda: out.append(_gate()), daemon=True)
    try:
        t.start()
        t.join(0.2)
        assert not t.is_alive(), "the gate blocked on a FIFO marker"
        assert out == [False]
    finally:
        if t.is_alive():   # release a blocked reader so the thread ends
            try:
                os.close(os.open(fifo, os.O_WRONLY | os.O_NONBLOCK))
            except OSError:
                pass
            t.join(5)


def test_dangling_symlink_marker_holds(home):
    (home / "state").mkdir()
    (home / "state" / "kanban-dispatch-pause.json").symlink_to(home / "state" / "nowhere")
    assert _gate() is False
    assert "unreadable" in kdp.status_line()


def test_unwritable_latch_pages_once(home, pages):
    kdp.engage("forgot", "apollo", now=0.0)
    (home / "state" / "kanban-dispatch-pause.paged").mkdir()   # the latch can never be written
    log = logging.getLogger("t")
    for dt in (1, 15 * 60, 30 * 60):
        assert _check(log, now=kdp.STALE_AFTER_S + dt) is True
    assert len(pages) == 1, "a send that could not be latched is remembered for this process"


def test_non_utf8_latch_reads_as_not_latched(home, pages):
    import time

    kdp.engage("forgot", "apollo", now=time.time() - kdp.STALE_AFTER_S - 60)
    (home / "state" / "kanban-dispatch-pause.paged").write_bytes(b"\xff\xfe")
    assert _gate() is False
    _join_page()
    assert len(pages) == 1


def test_latch_write_replaces_a_symlink_never_its_target(home, pages):
    target = home / "victim.bin"
    target.write_bytes(b"\xff\xfe")
    kdp.engage("forgot", "apollo", now=0.0)
    latch = home / "state" / "kanban-dispatch-pause.paged"
    latch.symlink_to(target)
    assert _check(logging.getLogger("t"), now=kdp.STALE_AFTER_S + 1) is True
    assert len(pages) == 1
    assert target.read_bytes() == b"\xff\xfe", "the link's target was opened for writing"
    assert not latch.is_symlink() and latch.read_text(encoding="utf-8").strip() == "0.000"


def test_fifo_latch_does_not_hang_the_send_thread(home, pages):
    kdp.engage("forgot", "apollo", now=0.0)
    latch = home / "state" / "kanban-dispatch-pause.paged"
    os.mkfifo(latch)
    kdp.check(logging.getLogger("t"), now=kdp.STALE_AFTER_S + 1)
    thread = kdp._page_thread
    thread.join(timeout=2)
    try:
        assert not thread.is_alive(), "the latch write opened the FIFO and waits for a reader"
        assert kdp._page_inflight is False and len(pages) == 1
        assert latch.is_file() and not latch.is_fifo()
    finally:
        if thread.is_alive():   # release the hung open so the test process can exit
            fd = os.open(latch, os.O_RDONLY | os.O_NONBLOCK)
            thread.join(timeout=5)
            os.close(fd)


def test_hung_pager_starts_one_send_past_the_backoff(home, monkeypatch):
    import threading

    release = threading.Event()
    sent = []

    def _hung(body):
        sent.append(body)
        release.wait(30)
        return True

    monkeypatch.setattr(kdp, "_page", _hung)
    kdp.engage("forgot", "apollo", now=0.0)
    log = logging.getLogger("t")
    try:
        for dt in (1, 605, 6000):
            assert kdp.check(log, now=kdp.STALE_AFTER_S + dt) is True
        names = [t.name for t in threading.enumerate() if t.name == "kanban-dispatch-pause-page"]
        assert len(sent) == 1 and len(names) == 1, (sent, names)
    finally:
        release.set()


def test_fleet_stop_closes_the_gate_without_a_marker(home, monkeypatch):
    from agent import estop

    assert _gate() is True
    monkeypatch.setattr(estop, "check_paused", lambda *_a, **_k: True)
    assert not kdp.marker_path().exists()
    assert _gate() is False


def test_check_returns_fast_with_a_slow_pager(home, monkeypatch):
    import time

    monkeypatch.setattr(kdp, "_page", lambda body: time.sleep(2) or True)
    kdp.engage("forgot", "apollo", now=0.0)
    t0 = time.monotonic()
    assert kdp.check(logging.getLogger("t"), now=kdp.STALE_AFTER_S + 1) is True
    assert time.monotonic() - t0 < 0.2


# ---- t_af2197c9: loose ends from the #772 desk read ----

def test_lone_surrogate_marker_reads_unreadable_and_pages_once(home, pages):
    path = _write_marker(home, b'{"by": "x", "reason": "\\ud800", "engaged_at": 1000}')
    old = 1000.0
    os.utime(path, (old, old))
    state = kdp.get_state()
    assert state["unreadable"] is True and state["reason"] is None, state
    line = kdp.status_line(now=old + 60)
    assert "unreadable" in line
    line.encode("utf-8")
    assert _check(logging.getLogger("t"), now=old + kdp.STALE_AFTER_S + 1) is True
    assert len(pages) == 1
    pages[0].encode("utf-8")


def test_engage_with_a_lone_surrogate_reads_back_readable(home):
    kdp.engage("bad byte \udcff here", "apollo", now=100.0)
    state = kdp.get_state()
    assert state["unreadable"] is False and state["by"] == "apollo", state
    kdp.status_line().encode("utf-8")


@pytest.mark.parametrize("reason", ["r" * 70000, "\u00e9" * 70000, "\U0001f600" * 70000],
                         ids=["ascii", "bmp", "astral"])
def test_overlong_reason_is_truncated_to_fit_the_read_cap(home, reason):
    path = kdp.engage(reason, "apollo", now=100.0)
    assert path.stat().st_size <= kdp.READ_CAP
    state = kdp.get_state()
    assert state["unreadable"] is False and state["by"] == "apollo" and state["engaged_at"] == 100.0, state
    assert state["reason"].endswith(kdp.TRUNCATED_MARK) and state["reason"].startswith(reason[:100])


def test_short_reason_is_not_truncated(home):
    kdp.engage("decoy trip", "apollo", now=100.0)
    assert kdp.get_state()["reason"] == "decoy trip"


def test_oversize_regular_file_with_valid_json_prefix_is_unreadable(home):
    head = b'{"by": "x", "reason": "r", "engaged_at": 1000}'
    _write_marker(home, head + b" " * (kdp.READ_CAP - len(head)) + b"trailing garbage" * 400)
    state = kdp.get_state()
    assert state["unreadable"] is True and state["by"] is None, state


def test_resume_lifts_an_empty_directory_marker(home):
    (home / "state").mkdir()
    kdp.marker_path().mkdir()
    assert kdp.is_paused() is True
    r = _cli(home, "dispatch-resume")
    assert r.returncode == 0 and "resumed" in r.stdout, (r.stdout, r.stderr)
    assert kdp.is_paused() is False


def test_resume_refuses_a_non_empty_directory_marker_without_a_traceback(home):
    (home / "state").mkdir()
    kdp.marker_path().mkdir()
    (kdp.marker_path() / "keep").write_text("x")
    r = _cli(home, "dispatch-resume")
    assert r.returncode != 0
    out = r.stdout + r.stderr
    assert str(kdp.marker_path()) in out and "STILL PAUSED" in out, out
    assert "Traceback" not in out, out
    assert kdp.is_paused() is True


# ---- t_81d42ebf: the #774 Prism P2s, mutation survivors and the agent-resume ruling ----

def test_engage_writes_the_sized_bytes_even_where_write_text_would_add_cr(home, monkeypatch):
    """Prism 47ed099384ab: on Windows Path.write_text turns each LF into CRLF, pushing a body cut to READ_CAP
    over it. Simulated here by a write_text that translates as Windows does; the marker must not use it."""
    real = Path.write_text
    monkeypatch.setattr(Path, "write_text", lambda self, data, *a, **k: real(self, data, *a, **{**k, "newline": "\r\n"}))
    path = kdp.engage("r" * 70000, "apollo", now=100.0)
    data = path.read_bytes()
    assert b"\r" not in data and len(data) <= kdp.READ_CAP, len(data)
    assert data == (json.dumps(json.loads(data), indent=2) + "\n").encode("utf-8"), "not the text that was sized"
    state = kdp.get_state()
    assert state["unreadable"] is False and state["by"] == "apollo", state


def test_non_string_reason_reads_unreadable_and_stats_json_encodes(home):
    """Prism 94d039ee143a: a list reason holding a lone surrogate read as readable, then broke stats --json."""
    assert _cli(home, "--board", "default", "init").returncode == 0
    _write_marker(home, b'{"by": "apollo", "reason": ["\\ud800"], "engaged_at": 1000}')
    state = kdp.get_state()
    assert state["unreadable"] is True and state["reason"] is None and state["by"] is None, state
    r = subprocess.run([sys.executable, "-m", "hermes_cli.main", "kanban", "--board", "default", "stats", "--json"],
                       cwd=ROOT, capture_output=True, env={**os.environ, "HERMES_HOME": str(home),
                       "HERMES_KANBAN_HOME": str(home), "HOME": str(home.parent), "PYTHONIOENCODING": "utf-8"},
                       timeout=120)
    assert r.returncode == 0, r.stderr.decode("utf-8", "replace")
    assert json.loads(r.stdout.decode("utf-8"))["dispatch_pause"]["unreadable"] is True


@pytest.mark.parametrize("body", [b'{"by": 7, "reason": "r", "engaged_at": 1000}',
                                  b'{"by": "x", "reason": {"a": 1}, "engaged_at": 1000}'], ids=["int-by", "dict-reason"])
def test_non_string_by_or_reason_reads_unreadable(home, body):
    _write_marker(home, body)
    assert kdp.get_state()["unreadable"] is True


def test_overlong_by_is_cut_and_reads_back_readable(home):
    """Mutation survivor: cutting only `reason` left an over-long `by` over READ_CAP."""
    path = kdp.engage("x", "b" * 80000, now=100.0)
    assert path.stat().st_size <= kdp.READ_CAP
    state = kdp.get_state()
    assert state["unreadable"] is False and state["reason"] == "x", state
    assert state["by"].endswith(kdp.TRUNCATED_MARK) and state["by"].startswith("b" * 1000)


def test_agent_session_resume_needs_the_operator_token(home, tmp_path):
    """Operator ruling (t_81d42ebf): lifting the pause is the operator's act. A `hermes kanban dispatch-resume`
    run from an agent session is refused without the operator token; pausing from one stays allowed."""
    agent = {"HERMES_SESSION_ID": "s-agent"}
    r = _cli(home, "dispatch-pause", "--reason", "agent stop", "--by", "apollo", extra_env=agent)
    assert r.returncode == 0, r.stderr
    r = _cli(home, "dispatch-resume", extra_env=agent)
    assert r.returncode != 0 and "operator" in r.stderr and "STILL PAUSED" in r.stderr, (r.stdout, r.stderr)
    assert kdp.is_paused() is True
    r = _cli(home, "dispatch-resume", extra_env={"HERMES_KANBAN_TASK": "t_deadbeef"})
    assert r.returncode != 0 and kdp.is_paused() is True, (r.stdout, r.stderr)
    token_file = _operator_token_path(home)
    token_file.parent.mkdir(parents=True, exist_ok=True)
    token_file.write_text("op-secret\n")
    r = _cli(home, "dispatch-resume", extra_env={**agent, "KANBAN_OPERATOR_TOKEN": "not-it"})
    assert r.returncode != 0 and kdp.is_paused() is True, (r.stdout, r.stderr)
    r = _cli(home, "dispatch-resume", extra_env={**agent, "KANBAN_OPERATOR_TOKEN": "op-secret"})
    assert r.returncode == 0 and "resumed" in r.stdout, (r.stdout, r.stderr)
    assert kdp.is_paused() is False


def _operator_token_path(home):
    from hermes_cli import kanban_db as kb
    return kb.operator_token_path()


def test_hand_typed_slash_resume_is_not_the_agent_gate(home, monkeypatch):
    """The interactive CLI/TUI `/kanban dispatch-resume` is the machine's user: the agent-session gate is for the
    shell command an agent runs, not for a hand-typed slash in a session that has a session id."""
    from hermes_cli.kanban import run_slash

    monkeypatch.setenv("HERMES_SESSION_ID", "s-cli")
    monkeypatch.delenv("KANBAN_OPERATOR_TOKEN", raising=False)
    kdp.engage("containment", "apollo")
    assert "resumed" in run_slash("dispatch-resume")
    assert kdp.is_paused() is False


@pytest.mark.parametrize("argv", [("dispatch-resume",), ("--board", "default", "dispatch-resume"),
                                  ("dispatch-pause", "--reason", "web", "--by", "web")])
def test_web_chat_child_is_refused_on_the_parsed_verb(home, argv):
    """A CLI child tui_gateway starts for a browser request (cli.exec, shell.exec) carries HERMES_KANBAN_WEB_CHAT
    (operator ruling (a), Prism 0f283be681df): pause and resume are refused, whatever the argv spelling."""
    kdp.engage("containment", "apollo", now=100.0)
    r = _cli(home, *argv, extra_env={"HERMES_KANBAN_WEB_CHAT": "1"})
    assert r.returncode != 0 and "refused" in r.stderr and "web chat" in r.stderr, (r.stdout, r.stderr)
    assert kdp.is_paused() is True and kdp.get_state()["by"] == "apollo"


def test_cut_order_follows_serialized_bytes_not_characters(home):
    """Prism 2435ed2581a9: 6,000 emoji serialize to 72,000 bytes, more than a 7,000-char ASCII `by`; the reason is
    cut and the `by` survives whole."""
    path = kdp.engage("\U0001F600" * 6000, "a" * 7000, now=100.0)
    assert path.stat().st_size <= kdp.READ_CAP
    state = kdp.get_state()
    assert state["unreadable"] is False and state["by"] == "a" * 7000, (state["by"] or "")[:40]
    assert state["reason"].endswith(kdp.TRUNCATED_MARK)
