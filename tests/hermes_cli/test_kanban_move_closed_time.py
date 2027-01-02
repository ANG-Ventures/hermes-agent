"""What a board move does while the board is closed, whom its new home must reach, and the way out when that home is
lost (t_d96f1551). The homes and their ``ssh`` are test_kanban_coordinator's."""
from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from hermes_cli import kanban_coordinator as kco
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_move_fit as fitness
from hermes_cli import kanban_move_steps as steps
from hermes_cli import kanban_transfer

from tests.hermes_cli import test_kanban_coordinator as _moves
from tests.hermes_cli.test_kanban_coordinator import REMOTE_CMD, _card_with_file

hosts = _moves.hosts
pytestmark = pytest.mark.platforms("posix")
_MOVES = pytest.mark.slow_test(180, reason="whole moves, each step a `hermes` process of its own")
ARCHIVES = ("kanban-archive.db", "kanban-events-archive.db")


def _notes(db: Path) -> list:
    conn = sqlite3.connect(db)
    try:
        return [row[0] for row in conn.execute("SELECT note FROM history ORDER BY rowid")]
    finally:
        conn.close()


@_MOVES
@_moves.needs_rsync
@pytest.mark.parametrize("mode", ["wal", "delete"])
def test_only_an_archive_written_since_the_first_copy_is_copied_again_while_the_board_is_closed(hosts, monkeypatch, mode):
    a = hosts("a")
    _card_with_file()
    for name in ARCHIVES:
        conn = sqlite3.connect(a / name)
        conn.execute(f"PRAGMA journal_mode={mode}")
        conn.execute("CREATE TABLE history (note TEXT)")
        conn.execute("INSERT INTO history VALUES ('before')")
        conn.commit()
        conn.close()
        os.utime(a / name, (1_700_000_000, 1_700_000_000))
    copied, copy = [], kanban_transfer._snapshot_db
    monkeypatch.setattr(kanban_transfer, "_snapshot_db", lambda source, staged: (copied.append(source.name), copy(source, staged)))
    # the stop command runs between the two copies: a late write, to one of the two
    write = f"import sqlite3; c = sqlite3.connect({str(a / ARCHIVES[1])!r}); c.execute(\"INSERT INTO history VALUES ('late')\"); c.commit()"
    script = a / "late.py"
    script.write_text(write)
    kco.move(kco.MovePlan(to="b", remote_cmd=REMOTE_CMD, stop_cmd=f"{sys.executable} {script}"))
    assert copied.count(ARCHIVES[0]) == 1 and copied.count(ARCHIVES[1]) == 2 and copied.count("kanban.db") == 2
    b = hosts("b")
    assert kco.read_pointer(b).state == kco.HERE
    assert _notes(b / ARCHIVES[0]) == ["before"] and _notes(b / ARCHIVES[1]) == ["before", "late"]


def test_a_last_pack_keeps_no_copy_of_another_move_or_of_a_write_too_fresh_to_tell(hosts):
    a = hosts("a")
    _card_with_file()
    archive = a / ARCHIVES[0]
    archive.write_bytes(b"")
    conn = sqlite3.connect(archive)
    conn.execute("CREATE TABLE history (note TEXT)")
    conn.commit()
    conn.close()
    assert kco._stamp(archive) == []                                # written just now
    kco.pack(a, final=False, token="one")
    assert kco.pack(a, final=True, token="one")["kept"] == []
    kco.point(a, state=kco.HERE, token="one")
    os.utime(archive, (1_700_000_000, 1_700_000_000))
    kco.pack(a, final=False, token="two")
    kco._reservation(a).unlink()
    assert kco.pack(a, final=True, token="three")["kept"] == []     # the copies there are of another move


def test_an_archive_whose_wal_is_folded_in_while_it_is_looked_at_is_copied_again(hosts, monkeypatch):
    a = hosts("a")
    _card_with_file()
    archive = a / ARCHIVES[0]
    conn = sqlite3.connect(archive)
    conn.execute("PRAGMA journal_mode=wal")
    conn.execute("CREATE TABLE history (note TEXT)")
    conn.close()
    os.utime(archive, (1_700_000_000, 1_700_000_000))
    kco.pack(a, final=False, token="one")
    late = sqlite3.connect(archive)
    late.execute("INSERT INTO history VALUES ('late')")
    late.commit()
    look, wal = os.stat, f"{os.path.realpath(archive)}-wal"

    def closes_first(path, *args, **kw):
        if str(path) == wal:
            late.close()                # the last connection: SQLite checkpoints and removes the WAL
            os.utime(archive, (1_700_000_100, 1_700_000_100))       # not refused for being fresh
        return look(path, *args, **kw)
    monkeypatch.setattr(os, "stat", closes_first)
    last = kco.pack(a, final=True, token="one")
    assert not os.path.exists(wal)
    assert last["kept"] == [] and _notes(a / "kanban" / kco.STAGING / "out" / ARCHIVES[0]) == ["late"]


def _pool(root: Path, key: Path, states: dict) -> None:
    (root / "fleet").mkdir()
    (root / "fleet" / "fleet-roles.json").write_text(json.dumps({"schema": 1, "hosts": {
        h: {"roles": {"kanban-worker": {}}, "state": state} for h, state in states.items()}}))
    (root / "fleet" / "kanban-pool.json").write_text(json.dumps({
        "schema": 1, "ssh_user": "ace", "ssh_identity": str(key), "capacity_pct": 0.8, "priority": list(states),
        "profiles": ["alpha"], "hosts": {h: {"enabled": True, "absence": "optional"} for h in states}}))


def test_a_new_home_must_reach_three_in_four_of_the_active_pool_hosts(tmp_path, monkeypatch):
    key = tmp_path / "worker-key"
    key.write_text("k")
    _pool(tmp_path, key, {"h1": "active", "h2": "active", "h3": "active", "h4": "active", "h5": "draining"})
    silent: set = set()

    def ask(argv, **_kw):
        host = next(h for h in ("h1", "h2", "h3", "h4", "h5") if f"ace@{h}" in argv)
        if host in silent and host == "h4":
            raise subprocess.TimeoutExpired(argv, 1)         # one that hangs is one that does not answer
        return SimpleNamespace(returncode=255 if host in silent else 0)
    monkeypatch.setattr(kco, "_run", ask)
    old = {"host": "the-studio", "commit": "c", "pool_hosts": 5}

    def judged(origin=""):
        fit = {**fitness.fit(tmp_path), "host": "gpu", "commit": "c", "guest_off": "", "backup_fault": ""}
        fitness.refuse_unfit(old, fit, origin)
        return fit["pool_hosts_active"], fit["pool_hosts_answered"], fit["pool_hosts_silent"]
    assert judged() == (4, 4, [])
    silent.add("h4")
    assert judged() == (4, 3, ["h4"])
    silent.add("h2")
    with pytest.raises(kco.MoveRefused, match=r"2 of 4 active pool hosts answer .* 75% \(no answer: h2, h4\)"):
        judged()
    assert judged("gpu") == (4, 2, ["h2", "h4"])              # home again: it starts its own cards
    silent.update(("h1", "h3"))
    with pytest.raises(kco.MoveRefused, match="no pool host answers the worker key"):
        judged("gpu")


def test_a_pool_with_every_host_draining_is_no_pool_for_a_home_that_starts_no_card_itself(tmp_path, monkeypatch):
    key = tmp_path / "worker-key"
    key.write_text("k")
    _pool(tmp_path, key, {"h1": "draining", "h2": "draining"})
    monkeypatch.setattr(kco, "_run", lambda *_a, **_kw: SimpleNamespace(returncode=255))
    fit = {**fitness.fit(tmp_path), "host": "gpu", "commit": "c", "guest_off": "", "backup_fault": ""}
    for placed in (2, 0):               # whether or not the old home places cards on a pool
        old = {"host": "the-studio", "commit": "c", "pool_hosts": placed}
        for origin in ("", "the-studio"):
            with pytest.raises(kco.MoveRefused, match=r"would start no card.*none of its 2 pool host\(s\) is active"):
                fitness.refuse_unfit(old, fit, origin)
        fitness.refuse_unfit(old, fit, "gpu")                   # home again: it starts its own cards


@_MOVES
@_moves.needs_rsync
def test_a_take_on_this_computer_that_stalls_on_its_disk_does_not_hold_the_move(hosts, monkeypatch):
    a = hosts("a")
    task = _card_with_file()
    kco.move(kco.MovePlan(to="b", remote_cmd=REMOTE_CMD))
    b = hosts("b")
    hosts("a")
    disk, done, publish = threading.Event(), threading.Event(), kco._publish

    def stalls(*args):
        disk.wait(120)
        publish(*args)
        done.set()
    monkeypatch.setattr(kco, "_publish", stalls)
    monkeypatch.setattr(steps, "TAKE_S", 3)
    monkeypatch.setattr(steps, "ASK_ONCE_S", 3)
    began = time.monotonic()
    try:
        with pytest.raises(kco.MoveUnsettled, match="did not say whether it took the board"):
            kco.move(kco.MovePlan(to="here", reach="a", remote_cmd=REMOTE_CMD))
        assert time.monotonic() - began < 100                # not the 120 s of the disk
        assert kco._pointer_file(a).state == kco._pointer_file(b).state == kco.MOVING       # no home writes on a guess
    finally:
        disk.set()
    assert done.wait(60)
    monkeypatch.setattr(kco, "_runs", lambda _mover: False)
    assert kco.recover(a)["taken"] is True
    assert kco.read_pointer(a).state == kco.HERE and kco.read_pointer(b).state == kco.AWAY
    with kbc.connect_closing() as conn:
        kb.add_comment(conn, task, "home", "writes here")


def test_the_written_way_to_open_the_old_home_when_the_new_one_is_lost(hosts):
    page = _moves.REPO / "apps/docs/content/en/user-guide/features/kanban.md"
    commands = re.search(r'```bash title="open the old home by hand"\n(.*?)```', page.read_text(encoding="utf-8"), re.DOTALL)
    assert commands
    by_hand = lambda **env: subprocess.run(["/bin/sh", "-c", commands[1]], cwd=a, env={**os.environ, **env},
                                           capture_output=True, text=True, check=False)
    a = hosts("a")
    task = _card_with_file()
    assert by_hand().returncode                                # no move stopped here: it changes nothing
    kco.pack(a, final=True, token="gone", to_home="lost-host", route={"ssh": "lost", "remote_cmd": "hermes"})
    assert by_hand().returncode and kco._pointer_file(a).state == kco.MOVING       # not asked yet: it opens by itself
    kco.asking(a, "gone")
    with pytest.raises(kco.KanbanBoardAway), kbc.connect_closing():
        pass
    asked = kco._record(a)
    kco._write_record(a, {**asked, "taken": True})             # the new home had the board: never opened by hand
    assert by_hand(PYTHONOPTIMIZE="1").returncode and kco._pointer_file(a).state == kco.MOVING
    kco._write_record(a, asked)
    done = by_hand()
    assert done.returncode == 0, done.stderr
    told = kco.status(a)
    assert kco.read_pointer(a).state == kco.HERE and not {"move", "gave", "stale"} & set(told)
    with kbc.connect_closing() as conn:
        kb.add_comment(conn, task, "home", "writes again")
    kco.pack(a, final=False, token="next", to_home="other-host")
    assert kco._record(a)["epoch"] == 2                        # above the epoch the lost home may have taken
