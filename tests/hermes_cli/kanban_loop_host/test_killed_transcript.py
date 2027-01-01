"""The transcript of a run that was killed on its pool host comes home (t_19410f34).

A loop sends its store as its last act, so a reclaimed run sent none: 191 runs in seven days. Only ssh is missing here:
the fake one runs the product's remote command on this machine, and the import is a process of its own, as it is live.
"""
from __future__ import annotations

import contextlib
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

from tests.hermes_cli.test_kanban_loop_host import COMMIT, REPO, _events, _run_store, _serve
from tests.hermes_cli.test_kanban_loop_reattach import _answered, _answering, _ended_run, _fake_ssh
from tests.waiting import wait_until

pytestmark = [pytest.mark.platforms("linux", "macos"), pytest.mark.usefixtures("execution_from_env")]


@pytest.fixture(autouse=True)
def fetching(monkeypatch):
    monkeypatch.setattr(transcript, "_fetching", {})
    monkeypatch.setattr(kanban_loop_host, "_asking", {})
    monkeypatch.setattr(kanban_loop_host, "_settled_below", {})
    return transcript._fetching


def _pool_host(tmp_path, monkeypatch):
    """``pool-1`` is this machine: its ``ssh`` runs the command it is given, in a home that has the commit's generation."""
    _fake_ssh(tmp_path, monkeypatch, "")
    gen = tmp_path / "there" / ".hermes-worker" / "hermes-cli" / f"gen-{COMMIT[:12]}"
    python = gen / "venv" / "bin" / "python"
    python.parent.mkdir(parents=True)
    python.write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} "$@"\n', encoding="utf-8")
    python.chmod(0o755)
    (gen / "checkout").symlink_to(REPO)
    monkeypatch.setattr(stub_mod, "HOST_GATE", str(python))
    (tmp_path / "bin" / "ssh").write_text(
        f'#!/bin/sh\nfor last; do :; done\necho a login banner\nHOME={shlex.quote(str(tmp_path / "there"))} exec sh -c "$last"\n',
        encoding="utf-8")


def _beside(store):
    return {p.name for p in store.parent.iterdir() if not p.name.startswith("state.db")}


def _tick(conn, fetching):
    kbd.detect_crashed_workers(conn)
    wait_until(lambda: all(f.proc is None or f.proc.poll() is not None for f in fetching.values()), timeout=120)


def _owe(conn, tid, run_id, **more):
    with kb.write_txn(conn):
        kb._append_event(conn, tid, transcript.OWED, {"host": "pool-1", "transcript": "/h/state.db", **more}, run_id=run_id)


def _ending(codes):
    """A ``start`` whose fetches end with these exit codes, one after the other."""
    started = []

    def start(_conn, event, said):
        started.append(event.run_id)
        return subprocess.Popen([sys.executable, "-c", f"print('why'); raise SystemExit({codes[len(started) - 1]})"], stdout=said)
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
        for _ in range(3):                      # starts the fetch, reads its end, finds nothing owed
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


def test_a_failed_fetch_is_made_again_later_and_a_host_without_the_store_ends_it(card, monkeypatch, fetching):
    run_id, (start, started) = _ended_run(card), _ending([1, 1, transcript.NO_STORE])
    ahead = [0.0]
    monkeypatch.setattr(transcript.time, "monotonic", lambda real=time.monotonic: real() + ahead[0])

    def look():
        transcript.bring_home(conn, start)
        for state in fetching.values():
            if state.proc is not None:
                state.proc.wait()
        transcript.bring_home(conn, start)
    with kb.connect_closing() as conn:
        _owe(conn, card, run_id)
        _owe(conn, card, run_id)                # one run, one fetch
        look()
        look()
        assert started == [run_id]              # not due again yet
        ahead[0] += transcript.RETRY_SECONDS
        look()
        ahead[0] += transcript.RETRY_SECONDS
        look()
        assert started == [run_id] * 2          # the second wait is longer
        ahead[0] += transcript.RETRY_SECONDS
        look()
        assert started == [run_id] * 3 and _events(card, transcript.CAME) == [{"how": "no store"}]
        look()
        assert len(started) == 3 and not fetching


def test_no_more_fetches_than_the_cap_run_at_one_time(card, fetching):
    run_id = _ended_run(card)
    start, started = _ending([0] * 9)
    with kb.connect_closing() as conn:
        for n in range(transcript.FETCHES + 2):
            _owe(conn, card, run_id + n)
        transcript.bring_home(conn, start)
        assert len(started) == transcript.FETCHES
        for state in fetching.values():
            if state.proc is not None:
                state.proc.wait()
        transcript.bring_home(conn, start)
        transcript.bring_home(conn, start)
        assert len(started) == transcript.FETCHES + 2
        for state in fetching.values():
            state.proc.wait()
        transcript.bring_home(conn, start)
        assert len(_events(card, transcript.CAME)) == transcript.FETCHES + 2
