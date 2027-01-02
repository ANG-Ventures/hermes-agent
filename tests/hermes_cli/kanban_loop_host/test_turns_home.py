"""The turns of a worker run on a pool host reach the board host's Blackbox store (t_2df81596).

Only ``state.db`` came home, so $362.61 of Claude Duet worker turns of 2026-12-31 were in no cost report: Duet has no
relay log that could stand in for the turn's own row.
"""
from __future__ import annotations

import contextlib
import json
import signal
import sqlite3
import subprocess
import sys
import time

import pytest

from agent import duet_receipt as dr
from agent.usage_pricing import CanonicalUsage
from plugins.blackbox import move, store
from plugins.blackbox.record import TurnRecord
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_loop_remote as remote
from hermes_cli import kanban_loop_stub as stub_mod
from hermes_cli import kanban_loop_transcript as transcript

from tests.hermes_cli.kanban_loop_host.test_killed_transcript import _owe, _pool_host, _tick, fetching  # noqa: F401
from tests.hermes_cli.test_kanban_loop_host import COMMIT, REPO, _events, _run_store, _serve
from tests.hermes_cli.test_kanban_loop_reattach import _ended_run

pytestmark = [pytest.mark.platforms("linux", "macos"), pytest.mark.usefixtures("execution_from_env")]
USD = 2.3625


def _record_turn(monkeypatch, run_home, turn_id="run-b:task:1"):
    """A Duet turn as the loop's own recorder leaves it in its run home: one answered call, its dollars on the turn. The
    loop is not told its host, so it records the board host's name for itself."""
    message = "%032x" % 7
    receipt = dr.parse({dr.SPENT: str(USD), dr.SEAT: "sub-vps-17", dr.CHANNEL: "chan_01isA4Ko", dr.MESSAGE: message},
                       "chatcmpl-" + message)
    with monkeypatch.context() as there:
        there.setenv("HERMES_HOME", str(run_home))
        now = time.time()
        store.insert_api_call(turn_id, 0, ts=now, provider="claude-duet", model="fable-t", usage=CanonicalUsage(),
                              sub_key="sub-vps-17", attribution="wire", http_status=200)
        assert store.insert_turn(TurnRecord(
            turn_id=turn_id, ts_start=now - 5, ts_end=now, profile="alpha", provider="claude-duet", model="fable-t",
            api_calls=1, cost_usd=USD, cost_status="estimated", cost_receipts=[receipt], placement_host="studio-local"))


def _booked(home):
    """What the usage ledger reads of the profile's store: each call, with its turn's dollars and receipt."""
    ledger = home / "profiles" / "alpha" / "blackbox" / "turns.db"
    if not ledger.exists():
        return []
    with contextlib.closing(sqlite3.connect(ledger)) as conn:
        return conn.execute(
            "SELECT t.turn_id, a.seq, a.provider, t.cost_usd, t.placement_host, "
            "json_extract(t.cost_receipts_json, '$[0].spent_usd') FROM turns t JOIN turn_api_calls a USING (turn_id) "
            "ORDER BY t.ts_start").fetchall()


WANT = [("run-b:task:1", 0, "claude-duet", USD, "pool-1", str(USD))]


def _finished(tmp_path, store_path):
    return _serve(tmp_path, f"""
        from pathlib import Path
        link.request("hello", home={str(store_path.parent)!r}, transcript={str(store_path)!r})
        r.send_transcript_home(link, Path({str(store_path.parent)!r}))
        link.request("exit", code=0)
    """)[0]


def test_a_finished_runs_turns_are_in_the_profiles_store_once(card, home, tmp_path, monkeypatch):
    run = _run_store(tmp_path / "run")
    _record_turn(monkeypatch, run.parent)
    for _ in range(2):                          # the same run again adds nothing
        assert _finished(tmp_path, run) == 0
        assert _booked(home) == WANT
    assert _events(card, transcript.OWED) == []


def test_a_killed_runs_turns_are_fetched_with_its_transcript(card, home, tmp_path, monkeypatch):
    run = _run_store(tmp_path / "there" / "run")
    _record_turn(monkeypatch, run.parent)
    _pool_host(tmp_path, monkeypatch)
    monkeypatch.setattr(stub_mod, "_die", lambda signum: None)

    class Reclaimed(stub_mod.Stub):
        def on_tick(self, msg):
            raise stub_mod._Stopped(signal.SIGTERM)

    with pytest.raises(stub_mod._Stopped):
        _serve(tmp_path, f"""
            link.request("hello", home={str(run.parent)!r}, transcript={str(run)!r})
            link.request("tick", progress_at=None)
        """, Reclaimed(COMMIT))
    assert _booked(home) == []
    with kb.connect_closing() as conn:
        _tick(conn, transcript._running)
    assert _events(card, transcript.CAME) == [{"how": "home"}]
    assert _booked(home) == WANT


def test_turns_that_were_not_taken_leave_the_run_owing_them(card, tmp_path, monkeypatch, capsys):
    run = _run_store(tmp_path / "run")
    _record_turn(monkeypatch, run.parent)

    def locked(_data, _host):
        raise sqlite3.OperationalError("database is locked")
    monkeypatch.setattr(move, "take", locked)
    assert _finished(tmp_path, run) == 0        # the run's own exit stands
    assert "database is locked" in capsys.readouterr().out
    assert [e["transcript"] for e in _events(card, transcript.OWED)] == [str(run)]


def test_turns_that_could_not_be_read_are_fetched_later(card, home, tmp_path, monkeypatch):
    """The transcript comes home at once. The turns stay owed, through a fetch that cannot read them either."""
    run = _run_store(tmp_path / "there" / "run")
    _record_turn(monkeypatch, run.parent)
    _pool_host(tmp_path, monkeypatch)
    there = run.parent / "blackbox"
    aside = there.rename(tmp_path / "aside")    # with its WAL, which holds the rows
    there.mkdir()
    (there / "turns.db").write_bytes(b"no database" * 99)
    assert _finished(tmp_path, run) == 0        # the run's own exit stands
    with contextlib.closing(sqlite3.connect(home / "profiles" / "alpha" / "state.db")) as conn:
        assert conn.execute("SELECT count(*) FROM sessions").fetchone() == (2,)
    assert [e["transcript"] for e in _events(card, transcript.OWED)] == [str(run)]
    with kb.connect_closing() as conn:
        _tick(conn, transcript._running)
        assert _events(card, transcript.CAME) == [] and _booked(home) == []
        assert "could not be read: DatabaseError" in _events(card, transcript.TRIED)[-1]["why"]
        (there / "turns.db").unlink()
        there.rmdir()
        aside.rename(there)
        monkeypatch.setattr(transcript, "FETCH_SECONDS", 0)     # the next fetch is due now
        _tick(conn, transcript._running)
    assert _events(card, transcript.CAME) == [{"how": "home"}]
    assert _booked(home) == WANT


def test_a_host_whose_commit_sends_no_turns_yet_leaves_the_run_owing_them(card, home, tmp_path, monkeypatch):
    """The next fetch, once the host has the commit that sends them, brings them."""
    run = _run_store(tmp_path / "there" / "run")
    _record_turn(monkeypatch, run.parent)
    older, answered = tmp_path / "older.json", tmp_path / "answered"
    _pool_host(tmp_path, monkeypatch, f"[ -e {answered} ] || {{ touch {answered}; exec cat {older}; }}")
    older.write_text(json.dumps({"packed": remote.pack_store(run)}) + "\n", encoding="utf-8")
    with kb.connect_closing() as conn:
        run_id = _ended_run(card)
        _owe(conn, card, run_id, commit=COMMIT, transcript=str(run))
        subprocess.run([sys.executable, "-m", transcript.__name__, str(kb.kanban_db_path()), card, str(run_id)],
                       check=True, cwd=REPO)
        assert _events(card, transcript.CAME) == []
        assert "sent no turns field" in _events(card, transcript.TRIED)[-1]["why"]
        _tick(conn, transcript._running)
    assert _events(card, transcript.CAME) == [{"how": "home"}]
    assert _booked(home) == WANT


def test_a_row_the_store_has_is_left_as_it_is(tmp_path, monkeypatch):
    """A late amount booked here after the first import survives a second one."""
    _record_turn(monkeypatch, tmp_path / "run")
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "here"))
    data = move.pack(tmp_path / "run")
    assert move.take(data, "pool-1") == 2
    with store._connect() as conn:
        conn.execute("UPDATE turns SET cost_usd = 9")
    assert move.take(data, "pool-1") == 0
    assert store.get_turn("run-b:task:1")["cost_usd"] == 9
    assert move.pack(tmp_path / "nothing") is None
