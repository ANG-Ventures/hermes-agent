"""What an operator had to do by hand around a board move, done by the move (t_e7ce37b1).

The homes and their ``ssh`` are test_kanban_coordinator's. F1 to F11 are the second reader's findings on t_c2350b0e.
"""
from __future__ import annotations

import contextlib
import json
import os
import shutil
import socket
import sqlite3
import stat
import subprocess
import threading
from pathlib import Path

import pytest

from hermes_cli import kanban_coordinator as kco
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import kanban_dispatch_pause as pause
from hermes_cli import kanban_home_files as khf
from hermes_cli import kanban_move_fit as fitness
from hermes_cli import kanban_move_steps as steps

from tests.hermes_cli import test_kanban_coordinator as _moves
from tests.hermes_cli.test_kanban_coordinator import REMOTE_CMD, _attachment, _card_with_file, _given
from tests.waiting import wait_until

hosts = _moves.hosts
pytestmark = pytest.mark.platforms("posix")
_MOVES = pytest.mark.slow_test(180, reason="whole moves, each step a `hermes` process of its own")
PLAN = kco.MovePlan(to="b", remote_cmd=REMOTE_CMD)


def _status(db: Path, task: str) -> str:
    with contextlib.closing(sqlite3.connect(db)) as conn:
        return conn.execute("SELECT status FROM tasks WHERE id = ?", (task,)).fetchone()[0]


# -- F1: nothing is claimed after the last copy ------------------------------------------------------------------

def test_a_tick_under_way_claims_no_card_after_the_last_copy(hosts, monkeypatch):
    """The tick opened the board before it closed. While it launches its first card the last pack runs; the second card
    must not start here, because it starts on the new home."""
    a = hosts("a")
    cards = {_card_with_file(), _card_with_file()}
    monkeypatch.setattr(kbd, "_system_memory_sample", dict, raising=False)
    monkeypatch.setattr("hermes_cli.profiles.profile_exists", lambda name: True, raising=False)
    started: list = []

    def spawn(task, workspace, **_kw):
        started.append(task.id)
        if len(started) == 1:               # it ended at once, so no running card refuses the move
            with kbc.connect_closing() as other:
                assert kb.complete_task(other, task.id, summary="done", expected_run_id=task.current_run_id)
            kco.pack(a, final=True, token="tok")
        return None
    with kbc.connect_closing() as conn, contextlib.suppress(kco.KanbanBoardAway):
        kbd.dispatch_once(conn, max_spawn=4, reconcile_orphans=False, spawn_fn=spawn)
    second = (cards - {started[0]}).pop()
    assert len(started) == 1
    assert _status(a / "kanban.db", second) == _status(a / "kanban" / kco.STAGING / "out" / "kanban.db", second) == "ready"
    with contextlib.closing(sqlite3.connect(a / "kanban.db")) as conn:      # not claimed and given back either
        assert conn.execute("SELECT COUNT(*) FROM task_runs WHERE task_id = ?", (second,)).fetchone() == (0,)


def test_a_claim_on_a_connection_from_before_the_close_is_refused(hosts):
    a = hosts("a")
    task = _card_with_file()
    with kbc.connect_closing() as conn:
        kco.pack(a, final=True, token="tok")
        with pytest.raises(kco.KanbanBoardAway):
            kb.claim_task(conn, task, claimer="here:1")
    assert _status(a / "kanban.db", task) == "ready" and kco.late_writes(a) == []


def test_a_claim_on_a_board_behind_a_link_is_refused_too(hosts, tmp_path):
    """SQLite names the file of a connection by its resolved path, which lies in no kanban home."""
    a = hosts("a")
    kb.create_board("team", name="Team")
    place = a / "kanban" / "boards" / "team"
    shutil.move(place, tmp_path / "big-disk")
    place.symlink_to(tmp_path / "big-disk")
    task = _card_with_file(board="team")
    with kbc.connect_closing(board="team") as conn:
        kco.pack(a, final=True, token="tok")
        with pytest.raises(kco.KanbanBoardAway):
            kb.claim_task(conn, task, claimer="here:1")
    assert _status(place / "kanban.db", task) == "ready"


def test_a_tick_that_does_not_end_costs_the_move_and_not_the_board(hosts, monkeypatch):
    a = hosts("a")
    task = _card_with_file()
    monkeypatch.setattr(steps, "TICK_S", 0.2)
    with kbc._dispatch_tick_lock(a / "kanban.db") as held:
        assert held
        with pytest.raises(kco.MoveRefused, match="dispatcher tick.*the board stays open here.*dispatch-pause"):
            kco.pack(a, final=True, token="tok")
        with kbc.connect_closing() as conn:
            kb.add_comment(conn, task, "op", "still open")
    assert kco.pack(a, final=True, token="tok")["final"] is True


# -- F2: attachment rows by the path they resolve to ---------------------------------------------------------------

@_MOVES
@_moves.needs_rsync
@pytest.mark.parametrize("linked", [".", "kanban", "kanban/attachments", "kanban/boards/team"])
def test_attachments_stored_behind_a_link_open_on_the_new_home(hosts, tmp_path, linked):
    a = hosts("a")
    kb.create_board("team", name="Team")
    place = a / linked
    place.mkdir(parents=True, exist_ok=True)
    shutil.move(place, tmp_path / "big-disk")
    Path(os.path.normpath(place)).symlink_to(tmp_path / "big-disk")
    board = "team" if linked.endswith("team") else None
    task = _card_with_file(board=board)
    assert str(tmp_path / "big-disk") in _attachment(task, board=board)[0].stored_path
    there = kco.move(PLAN)["dbs"]["kanban/boards/team/kanban.db" if board else "kanban.db"]
    assert (there["attachments_reanchored"], there["attachments_outside_root"], there["sample_opened"]) == (1, 0, 1)
    b = hosts("b")
    row = _attachment(task, board=board)[0]
    assert row.stored_path.startswith(f"{b}/") and Path(row.stored_path).read_bytes() == b"the attached report"


@_MOVES
def test_a_row_whose_file_the_move_would_not_bring_refuses_it_with_the_number(hosts, tmp_path, monkeypatch):
    a = hosts("a")
    _card_with_file()
    for place in (tmp_path / "outside", a / "attachments"):      # the second is below the home, where no board keeps files
        with monkeypatch.context() as elsewhere:
            elsewhere.setattr(kb, "attachments_root", lambda board=None, place=place: place)
            last = _card_with_file()
    with pytest.raises(kco.MoveRefused, match=rf"2 attachment row\(s\) .*nothing was changed.*{last} attachment \d+: "):
        kco.move(PLAN)
    assert kco.read_pointer(a).state == kco.HERE


def test_a_file_attached_elsewhere_during_the_first_copy_ends_the_move_and_the_board_stays(hosts, tmp_path, monkeypatch):
    a = hosts("a")
    kb.create_board("team", name="Team")
    _card_with_file()
    kco.pack(a, final=False, token="tok")
    with monkeypatch.context() as elsewhere:
        elsewhere.setattr(kb, "attachments_root", lambda board=None: tmp_path / "outside")
        late = _card_with_file(board="team")
    with pytest.raises(kco.MoveRefused, match=rf"1 attachment row\(s\).*kanban/boards/team/kanban.db: {late} attachment 1: .*--board"):
        kco.pack(a, final=True, token="tok")
    with kbc.connect_closing() as conn:
        assert kco.read_pointer(a).state == kco.HERE and kb.add_comment(conn, _card_with_file(), "op", "still open")


# -- F3: a backup of the new home, and a copy of the old file that looks healthy -----------------------------------

@_MOVES
def test_a_new_home_without_a_working_backup_is_refused(hosts):
    a = hosts("a")
    _card_with_file()
    b = a.parent / "b"
    for config, said in (("", "kanban.home_backup_check is not set"),
                         ("kanban:\n  home_backup_check: 'echo last backup is 3 days old; exit 4'\n", r"says no \(rc 4: last backup is 3")):
        (b / "config.yaml").write_text(config)
        with pytest.raises(kco.MoveRefused, match=f"not fit to be the board's home; nothing was changed.*{said}"):
            kco.move(PLAN)
    assert kco.read_pointer(a).state == kco.HERE
    (a / "config.yaml").write_text("")                          # the home that gives the board away needs none
    (b / "config.yaml").write_text("kanban:\n  home_backup_check: test -d kanban\n")        # run in that home
    fitness.refuse_unfit(fitness.fit(a), kco.End("b", REMOTE_CMD).call("fit", "--token", "tok"))


def test_the_backup_check_is_the_board_homes_own_and_not_the_active_profiles(hosts, monkeypatch):
    a = hosts("a")
    (a / "config.yaml").write_text("kanban:\n  home_backup_check: 'false'\n")
    profile = a / "profiles" / "other"
    profile.mkdir(parents=True)
    (profile / "config.yaml").write_text(_moves.BACKED_UP)
    monkeypatch.setenv("HERMES_HOME", str(profile))
    assert "says no (rc 1)" in fitness.fit(a)["backup_fault"]


def test_a_page_copy_of_the_old_file_is_named_and_stops_the_way_back(hosts, tmp_path, monkeypatch):
    monkeypatch.setattr(fitness, "COPIERS", ("litestream", "sh", "bash"))       # macOS names a script by its shell
    a = hosts("a")
    _card_with_file()
    tool = tmp_path / "litestream"
    tool.write_text("#!/bin/sh\nexec 3<\"$1\"\necho open\nread line\n")
    tool.chmod(tool.stat().st_mode | stat.S_IXUSR)
    with subprocess.Popen([str(tool), str(a / "kanban.db")], stdin=subprocess.PIPE, stdout=subprocess.PIPE) as copy:
        try:
            assert copy.stdout.readline() == b"open\n"
            _given(a, hosts("b"), "tok", hosts)
            told = kco.point(a, state=kco.AWAY, home=socket.gethostname(), ssh="b", remote_cmd=REMOTE_CMD, epoch=1, token="tok")
            assert len(told["still_copied"]) == 1 and told["still_copied"][0].endswith(f"(pid {copy.pid}): {a / 'kanban.db'}")
            with pytest.raises(kco.MoveRefused, match=f"pid {copy.pid}.*stop it, and start it again with a fresh copy"):
                fitness.refuse_unfit({"host": "b", "commit": fitness.fit(a)["commit"], "pool_hosts": 0}, fitness.fit(a, "back"), socket.gethostname())
        finally:
            copy.communicate(b"\n", timeout=30)
    assert fitness.page_copies(a) == []


# -- F5: an edit that adds no row is a late write, and nothing is deleted beside one -------------------------------

def _late_edit(a: Path, task: str) -> None:
    with contextlib.closing(sqlite3.connect(a / "kanban.db")) as held:
        held.execute("UPDATE tasks SET title = 'edited after the copy' WHERE id = ?", (task,))
        held.commit()


def test_an_edit_in_place_after_the_last_copy_is_named_and_keeps_the_old_home_whole(hosts):
    a = hosts("a")
    task = _card_with_file()
    profile = a / "profiles" / "alpha"
    profile.mkdir(parents=True)
    (profile / ".env").write_text("KEY=1")
    (profile / khf.MARK).write_text("the-studio\n")
    (profile / khf.SENT_FILES).write_text(json.dumps({".env": khf._sha(b"KEY=1")}))
    b = hosts("b")
    _given(a, b, "out", hosts)
    assert kco.late_writes(a) == []
    _late_edit(a, task)
    told = kco.point(a, state=kco.AWAY, home=socket.gethostname(), ssh="b", remote_cmd=REMOTE_CMD, epoch=1, token="out")
    assert len(told["late_writes"]) == 1 and told["late_writes"][0].endswith("changed since: tasks")
    assert "keeps everything" in told["nothing_deleted"]
    assert told["left"] == [str(profile / ".env")] and (profile / ".env").read_text() == "KEY=1"

    # the board comes back over that copy: what it holds is kept where no later move deletes it
    earlier = a / "kanban" / kco.STAGING / "replaced"
    earlier.mkdir()
    (earlier / "from-an-earlier-move").write_text("x")
    hosts("b")
    kco.pack(b, final=True, token="back", to_home=socket.gethostname())
    hosts("a")
    shutil.copytree(b / "kanban" / kco.STAGING / "out", a / "kanban" / kco.STAGING / "in-back" / "db")
    kept = Path(kco.unpack(a, "back")["late_writes_kept_in"])
    assert kept.name == "kept-back" and (earlier / "from-an-earlier-move").exists()
    with contextlib.closing(sqlite3.connect(kept / "kanban.db")) as conn:
        assert conn.execute("SELECT title FROM tasks WHERE id = ?", (task,)).fetchone() == ("edited after the copy",)


def test_a_second_try_after_a_crash_keeps_the_late_writes_of_the_first(hosts, monkeypatch):
    """The first try put the incoming database in place and died. What lies there is no late write, and must not go
    over the one copy of them."""
    a = hosts("a")
    task = _card_with_file()
    b = hosts("b")
    _given(a, b, "out", hosts)
    kco.point(a, state=kco.AWAY, home=socket.gethostname(), ssh="b", remote_cmd=REMOTE_CMD, epoch=1, token="out")
    _late_edit(a, task)
    hosts("b")
    kco.pack(b, final=True, token="back", to_home=socket.gethostname())
    hosts("a")
    inbox = a / "kanban" / kco.STAGING / "in-back" / "db"
    shutil.copytree(b / "kanban" / kco.STAGING / "out", inbox)

    def died(*_args):
        raise KeyboardInterrupt
    with monkeypatch.context() as crash, pytest.raises(KeyboardInterrupt):
        crash.setattr(kco.guard, "arrive_paused", died)
        kco.unpack(a, "back")
    shutil.copytree(b / "kanban" / kco.STAGING / "out", inbox, dirs_exist_ok=True)
    kept = Path(kco.unpack(a, "back")["late_writes_kept_in"])
    titles = []
    for db in (kept / "kanban.db", a / "kanban.db"):
        with contextlib.closing(sqlite3.connect(db)) as conn:
            titles.append(conn.execute("SELECT title FROM tasks WHERE id = ?", (task,)).fetchone()[0])
    assert titles == ["edited after the copy", "move me"]


def test_an_edit_of_the_newest_row_of_a_big_table_is_named(hosts, monkeypatch):
    monkeypatch.setattr(steps, "HASHED_ROWS", 1)
    a = hosts("a")
    task = _card_with_file()
    with kbc.connect_closing() as conn:
        for text in ("one", "two", "three"):
            kb.add_comment(conn, task, "op", text)
    kco.pack(a, final=True, token="tok")
    with contextlib.closing(sqlite3.connect(a / "kanban.db")) as held:
        held.execute("UPDATE task_comments SET body = 'edited' WHERE id = (SELECT MAX(id) FROM task_comments)")
        held.commit()
    assert [late.rpartition(": ")[2] for late in kco.late_writes(a)] == ["task_comments"]


def test_the_copy_tools_own_tables_are_no_late_write(hosts):
    a = hosts("a")
    _card_with_file()
    with contextlib.closing(sqlite3.connect(a / "kanban.db")) as conn:
        conn.execute("CREATE TABLE _litestream_seq (id INTEGER PRIMARY KEY, seq INTEGER)")
        conn.commit()
        kco.pack(a, final=True, token="tok")
        conn.execute("INSERT INTO _litestream_seq VALUES (1, 1)")
        conn.commit()
    assert kco.late_writes(a) == []


# -- F6: the new home arrives paused, with the holds ---------------------------------------------------------------

def test_the_new_home_arrives_paused_and_a_refused_move_leaves_no_pause(hosts, monkeypatch):
    from gateway.kanban_watchers_common import _kanban_dispatch_allowed
    a = hosts("a")
    _card_with_file()
    b = hosts("b")
    _given(a, b, "tok", hosts)
    hosts("b")
    assert kco.read_pointer(b).state == kco.HERE and _kanban_dispatch_allowed() is False
    assert "board move tok" in pause.status_line() and pause.disengage()
    assert _kanban_dispatch_allowed() is True

    pause.engage("the operator's own", by="ace")                # a pause that was there is not written over, nor lifted
    kco.guard.arrive_paused(b, "next", "a-host")
    kco.guard.not_arrived("next")
    assert pause.get_state()["by"] == "ace"
    pause.disengage()
    kco.guard.arrive_paused(b, "died", "a-host")                # it died here, before it had the board
    assert kco.settle(b, "died")["taken"] is False and not pause.is_paused()


def test_the_standalone_dispatcher_starts_nothing_on_a_home_that_arrived_paused(hosts):
    a = hosts("a")
    _card_with_file()
    kco.guard.arrive_paused(a, "tok", "a-host")
    stop, ticks = threading.Event(), []

    def on_tick(result):
        ticks.append(result)
        stop.set()
    kbd.run_daemon(interval=0.01, stop_event=stop, on_tick=on_tick)
    assert "paused" in ticks[0].spawn_paused and not ticks[0].spawned


def test_the_holds_of_the_first_home_travel_and_are_lifted_with_it(hosts):
    from hermes_cli import kanban_pause_hold as kph
    now = khf.time.time()
    hold = {"schema": kph.FWA_SCHEMA, "id": "h1", "host": "ace-ai", "lanes": ["kanban"], "since": now - 60, "until": now + 3600,
            "end": {"kind": "time", "until": now + 3600}, "kind": "pause", "by": "ace"}
    a = hosts("a")
    fwa, manifest = a / "state/fwa/holds/ace-ai/h1.json", a / "state/fleet-pause/msa2-1/manifest.json"
    for path, doc in ((fwa, hold), (manifest, {"id": "m1", "host": "msa2-1", "phase": "paused"})):
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps(doc))
    (fwa.parent / ".lock").write_text("")
    (manifest.parent / "manifest.old-one.json").write_text("{}")        # history: no dispatcher reads it
    sent = khf.bundle(a)
    b = hosts("b")
    assert kph.destination_wait("ace-ai", {}) is None
    assert khf.take(b, sent)["want"] == {}
    assert "h1" in kph.destination_wait("ace-ai", {}) and kph.decide("msa2-1", "t_1", {})[0] == "wait"
    assert not (b / "state/fleet-pause/msa2-1/manifest.old-one.json").exists()

    own = b / "state/fwa/holds/ace-ai/made-here.json"           # a hold made on the new home is neither replaced nor lifted
    own.write_text(json.dumps({**hold, "id": "made-here"}))
    fwa.unlink()
    (fwa.parent / own.name).write_text(json.dumps({**hold, "id": "another"}))
    again = khf.bundle(hosts("a"), khf.read_stamp(b)["units"])
    hosts("b")
    assert "on this computer" in khf.check(b, again)[f"state/fwa/holds/ace-ai/{own.name}"]
    khf.take(b, again)
    assert json.loads(own.read_text())["id"] == "made-here"
    received = b / "state/fleet-pause/msa2-1/manifest.json"
    assert not (b / "state/fwa/holds/ace-ai/h1.json").exists() and received.exists()

    received.write_text(json.dumps({"id": "m1", "host": "msa2-1", "phase": "paused", "by": "changed here"}))
    unit = str(received.relative_to(b))
    assert unit not in khf.take(b, khf.bundle(a, khf.read_stamp(b)["units"]))["want"]      # nothing new was sent for it
    for have in (None, khf.read_stamp(b)["units"]):             # all of it again, as a move sends it; then a change there
        assert "changed on this computer" in khf.take(b, khf.bundle(a, have))["want"][unit]
        manifest.write_text(json.dumps({"id": "m2", "host": "msa2-1", "phase": "draining"}))
    assert json.loads(received.read_text())["by"] == "changed here"


def test_a_sent_hold_names_no_path_outside_the_hold_directories(hosts):
    b = hosts("b")
    for unit in ("state/fwa/holds/../../../x.json", "state/fwa/holds/h/.lock.json", "state/fwa/holds/h/../x.json", "config.yaml"):
        assert khf._HOLD.fullmatch(unit) is None
        khf.take(b, {"from": "a", "digests": {unit: "0"}, "content": {unit: {"b64": "eA=="}}})
    assert not (b.parent / "x.json").exists() and not (b / "x.json").exists()
    assert (b / "config.yaml").read_text() == _moves.BACKED_UP


# -- F8: an old home that waits for an answer nobody brings --------------------------------------------------------

def test_a_home_left_closed_by_a_dead_move_pages_once_and_names_recover(hosts, monkeypatch):
    from gateway import kanban_pointer_fault as fault
    from gateway.kanban_watchers_common import _kanban_dispatch_allowed
    monkeypatch.setattr(fault, "_stuck_at", float("-inf"))
    a = hosts("a")
    (a / "scripts").mkdir()
    (a / "scripts" / "notify.py").write_text(
        "import pathlib, sys\nhere = pathlib.Path(__file__).parent\nwith open(here / 'sent', 'a') as fh:\n"
        "    fh.write(sys.argv[2].replace('\\n', ' ') + '\\n')\nsys.exit(int((here / 'rc').read_text()))\n")
    (a / "scripts" / "rc").write_text("3")
    sent = a / "scripts" / "sent"

    def pages() -> list:
        return sent.read_text().splitlines() if sent.exists() else []
    _card_with_file()
    kco.pack(a, final=True, token="tok", to_home="b-host")
    kco.asking(a, "tok")
    assert _kanban_dispatch_allowed() is False and fault._stuck_at == float("-inf")     # the move may still be at work
    kco._write_record(a, {**kco._record(a), "asked_at": khf.time.time() - steps.STUCK_S - 1})
    latch = a / "kanban" / kco.STAGING / "stuck-paged"
    assert [_kanban_dispatch_allowed() for _ in range(3)] == [False] * 3
    wait_until(lambda: len(pages()) == 1)
    assert "hermes kanban coordinator recover" in pages()[0] and "b-host" in pages()[0] and "tok" in pages()[0]
    assert not latch.exists()                                   # not delivered: tried again after the retry time
    (a / "scripts" / "rc").write_text("0")
    monkeypatch.setattr(fault, "_stuck_at", float("-inf"))
    _kanban_dispatch_allowed()
    wait_until(latch.exists)
    monkeypatch.setattr(fault, "_stuck_at", float("-inf"))      # as after a restart of the gateway
    _kanban_dispatch_allowed()
    assert fault._stuck_at == float("-inf") and len(pages()) == 2


# -- F11: macOS's own rsync ----------------------------------------------------------------------------------------

@pytest.mark.parametrize("version, first, taken", [("openrsync: protocol version 29", True, True),
                                                   ("openrsync: protocol version 29", False, False),
                                                   ("rsync  version 3.5.2  protocol version 33", True, False)])
def test_a_file_that_vanished_is_forgiven_as_openrsync_says_it_in_the_first_copy_only(
        hosts, tmp_path, monkeypatch, version, first, taken):
    tool = tmp_path / "bin" / "rsync"
    tool.write_text(f"#!/bin/sh\n[ \"$1\" = --version ] && echo '{version}' && exit 0\nexit 23\n")
    tool.chmod(tool.stat().st_mode | stat.S_IXUSR)
    here = steps.End()
    with contextlib.nullcontext() if taken else pytest.raises(kco.MoveRefused, match="rc 23"):
        steps._rsync(here, here, str(tmp_path / "x"), str(tmp_path / "y"), first=first)
