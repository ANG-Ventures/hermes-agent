"""The transcript of a run that was killed on its pool host comes home (t_19410f34).

A loop sends its store as its last act, so a reclaimed run sent none: 191 runs in seven days. Only ssh is missing here:
the fake one runs the product's remote command on this machine, and the import is a process of its own, as it is live.
"""
from __future__ import annotations

import contextlib
import json
import os
import shlex
import signal
import sqlite3
import subprocess
import sys
import time

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import kanban_loop_host
from hermes_cli import kanban_loop_stub as stub_mod
from hermes_cli import kanban_loop_transcript as transcript
from hermes_cli import kanban_worker_pool as kwp

from tests.hermes_cli.test_kanban_loop_host import COMMIT, REPO, _events, _run_store, _serve
from tests.hermes_cli.test_kanban_loop_reattach import _answered, _answering, _ended_run
from tests.waiting import wait_until

pytestmark = [pytest.mark.platforms("linux", "macos"), pytest.mark.usefixtures("execution_from_env")]

TREE = stub_mod.runtime_commit()        # what the fetch, a process of its own, has its host run; ``card`` fakes it here only


@pytest.fixture(autouse=True)
def fetching(monkeypatch):
    monkeypatch.setattr(transcript, "_running", [])
    monkeypatch.setattr(kanban_loop_host, "_asking", {})
    monkeypatch.setattr(kanban_loop_host, "_settled_below", {})
    return transcript._running


def _pool_host(tmp_path, monkeypatch, before=""):
    """``pool-1`` is this machine, in the pool's own files, for a fetch is a process of its own. Its ``ssh`` runs the shell
    line ``before``, then the command it is given, in a home that has the tree's generation."""
    fleet = kb.kanban_home() / "fleet"
    fleet.mkdir()
    (fleet / kwp.ROLES_FILE).write_text(json.dumps(
        {"schema": 1, "hosts": {"pool-1": {"roles": {"kanban-worker": {"slots": 1}}, "state": "active"}}}), encoding="utf-8")
    (fleet / kwp.SIDECAR_FILE).write_text(json.dumps(
        {"schema": 1, "ssh_user": "nobody", "ssh_identity": "/k/worker", "capacity_pct": 0.8, "priority": ["pool-1"], "profiles": ["alpha"],
         "hosts": {"pool-1": {"enabled": True, "absence": "optional"}}}), encoding="utf-8")
    gen = tmp_path / "there" / ".hermes-worker" / "hermes-cli" / f"gen-{TREE[:12]}"
    python = gen / "venv" / "bin" / "python"
    python.parent.mkdir(parents=True)
    python.write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} "$@"\n', encoding="utf-8")
    python.chmod(0o755)
    (gen / "checkout").symlink_to(REPO)
    fake = tmp_path / "bin" / "ssh"
    fake.parent.mkdir()
    gated = f"$(printf %s \"$last\" | sed 's#{stub_mod.HOST_GATE}#{python}#')"       # a test host has no gate installed
    run = f'FLEET_WORKER_SESSION=1 HOME={shlex.quote(str(tmp_path / "there"))} exec sh -c "{gated}"'
    fake.write_text(f"#!/bin/sh\nfor last; do :; done\necho a login banner\n{before}\n{run}\n", encoding="utf-8")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake.parent}{os.pathsep}{os.environ['PATH']}")


def _beside(store):
    return {p.name for p in store.parent.iterdir() if not p.name.startswith("state.db")}


def _tick(conn, fetching):
    kbd.detect_crashed_workers(conn)
    wait_until(lambda: all(p.poll() is not None for p in fetching), timeout=120)


def _owe(conn, tid, run_id, **more):
    with kb.write_txn(conn):
        kb._append_event(conn, tid, transcript.OWED, {"host": "pool-1", "transcript": "/h/state.db", **more}, run_id=run_id)


def _starting():
    """A ``start`` whose fetches end at once and write nothing, as one that was killed."""
    started = []

    def start(_conn, _board, event):
        started.append(event.run_id)
        return subprocess.Popen([sys.executable, "-c", ""])
    return start, started


def test_a_reclaimed_runs_transcript_comes_home(card, home, tmp_path, monkeypatch, fetching):
    store = _run_store(tmp_path / "there" / "run")
    left = _beside(store)
    _pool_host(tmp_path, monkeypatch)
    monkeypatch.setattr(stub_mod, "_die", lambda signum: None)

    class Reclaimed(stub_mod.Stub):
        def on_tick(self, msg):
            raise stub_mod._Stopped(signal.SIGTERM)

    with pytest.raises(stub_mod._Stopped):
        _serve(tmp_path, f"""
            link.request("hello", home={str(store.parent)!r}, transcript={str(store)!r})
            link.request("tick", progress_at=None)
        """, Reclaimed(COMMIT))
    assert [e["how"] for e in _events(card, stub_mod.ENDED)] == ["dead"]
    with kb.connect_closing() as conn:
        _tick(conn, fetching)
        fetching.clear()                        # a dispatcher of one tick is gone: the fetch wrote its end itself
        _tick(conn, fetching)
    assert _events(card, transcript.CAME) == [{"how": "home"}] and not fetching
    assert _beside(store) == left               # its host puts nothing in the emptied run home
    with contextlib.closing(sqlite3.connect(home / "profiles" / "alpha" / "state.db")) as conn:
        assert conn.execute("SELECT session_id, role FROM messages ORDER BY id").fetchall() == [
            ("run-a", "user"), ("run-b", "assistant")]


@pytest.mark.parametrize("taken", [True, False])
def test_a_loop_that_sent_its_transcript_owes_none_unless_it_was_refused(card, tmp_path, monkeypatch, taken):
    def importer(_data):
        if not taken:
            raise ImportError("a deploy replaced the code under this stub")
        return 2, 0, 2
    monkeypatch.setattr(stub_mod, "import_transcript", importer)
    store = _run_store(tmp_path / "run")
    code, _seen = _serve(tmp_path, f"""
        from pathlib import Path
        link.request("hello", home={str(store.parent)!r}, transcript={str(store)!r})
        r.send_transcript_home(link, Path({str(store.parent)!r}))
        link.request("exit", code=0)
    """)
    assert code == 0 and len(_events(card, stub_mod.ENDED)) == 1
    assert _events(card, transcript.OWED) == ([] if taken else [
        {"host": "pool-1", "commit": COMMIT, "transcript": str(store)}])


@pytest.mark.parametrize("started", [True, False])
def test_a_run_the_dispatcher_settles_owes_its_transcript_if_its_loop_began(card, started):
    run_id, (ask, _asked) = _ended_run(card), _answering('{"dead": true, "proof": "scan"}')
    said = {"host": "pool-1", "commit": COMMIT, "transcript": "/h/state.db"}
    with kb.connect_closing() as conn:
        if started:
            with kb.write_txn(conn):
                kb._append_event(conn, card, stub_mod.STARTED, {**said, "home": "/h"}, run_id=run_id)
        kanban_loop_host.settle_stops(conn, ask)
        _answered(kanban_loop_host)
        kanban_loop_host.settle_stops(conn, ask)
    assert _events(card, transcript.OWED) == ([said] if started else [])


def _fetch(card, run_id, *older):
    with kb.connect_closing() as conn:
        _owe(conn, card, run_id)
    subprocess.run([sys.executable, "-m", transcript.__name__, str(kb.kanban_db_path()), card, str(run_id), *older],
                   check=True, cwd=REPO)


def test_a_failed_fetch_says_why(card, tmp_path, monkeypatch):
    _pool_host(tmp_path, monkeypatch, "echo no route >&2; exit 7")
    _fetch(card, _ended_run(card))
    assert _events(card, transcript.TRIED) == [{"why": "OSError: the host ended with exit code 7: no route"}]


@pytest.mark.parametrize("older", [[], ["/h/state.db", "ssh", "-T"], ["pool-1", "/h/state.db", "ssh", "-T"]])
def test_a_dispatcher_from_before_a_deploy_starts_the_fetch_of_the_code_after_it(card, tmp_path, monkeypatch, older):
    """Live on 2027-01-01 every fetch ended with "No such file or directory: '-T'": the gateway had run since before the
    deploy that gave the fetch one more argument."""
    _pool_host(tmp_path, monkeypatch, f"exit {transcript.NO_STORE}")
    _fetch(card, _ended_run(card), *older)
    assert _events(card, transcript.CAME) == [{"how": "no store"}]      # a host without the store ends it


def test_dispatchers_of_one_tick_reach_every_owed_run_and_each_later_try_waits_longer(card, monkeypatch, fetching):
    first, (start, started) = _ended_run(card), _starting()
    runs, now = [first + n for n in range(transcript.FETCHES + 1)], [time.time()]
    monkeypatch.setattr(transcript.time, "time", lambda: now[0])

    def tick(after=0):
        now[0] += after
        fetching.clear()                        # a new process each time: it remembers nothing
        started.clear()
        with kb.connect_closing() as conn:
            transcript.bring_home(conn, start)
        return list(started)
    with kb.connect_closing() as conn:
        for run_id in [*runs, first]:           # one run owes twice: one fetch
            _owe(conn, card, run_id)
    assert [tick(), tick(), tick()] == [runs[:-1], runs[-1:], []]
    wait = transcript.FETCH_SECONDS + 2         # an event's time is whole seconds
    assert [tick(wait), tick()] == [runs[:-1], runs[-1:]]
    assert tick(wait) == []                     # the second wait is twice as long


def test_no_more_fetches_than_the_cap_run_at_one_time(card, fetching):
    run_id, (start, started) = _ended_run(card), _starting()
    with kb.connect_closing() as conn:
        for n in range(transcript.FETCHES + 2):
            _owe(conn, card, run_id + n)
        for _ in range(2):
            transcript.bring_home(conn, start)
            assert len(fetching) <= transcript.FETCHES
            for proc in fetching:
                proc.wait()
    assert len(started) == transcript.FETCHES + 2


def test_a_run_whose_host_left_the_pool_says_so(card, fetching):
    run_id = _ended_run(card)
    with kb.connect_closing() as conn:
        _owe(conn, card, run_id, host="gone", commit=COMMIT)
        transcript.bring_home(conn)
        fetching[0].wait()
    assert _events(card, transcript.TRIED)[-1] == {"why": "ValueError: gone is in no pool"}
