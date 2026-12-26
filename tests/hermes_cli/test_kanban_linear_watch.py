"""``hermes kanban linear-watch`` (t_adeb35a1): when a board's sync starts, and what the watch itself asks Linear.

Offline. Time is simulated: a round of the loop costs :data:`watch.TICK_S`, each fake reply ``REPLY_S`` and each sync
one process start on top. A sync is the real ``linear-sync`` verb run in this process against the GraphQL fake; its end
is when its simulated length has passed. The process mechanics (argv, group kill, instance lock) use real processes.
"""
from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import sqlite3
import sys

import pytest

from hermes_cli import kanban as kc
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_linear_out as lo
from hermes_cli import kanban_linear_quota as lq
from hermes_cli import kanban_linear_transport as lt
from hermes_cli import kanban_linear_watch as watch
from hermes_cli import kanban_mirror_egress as eg
from tests.hermes_cli.linear_fake import ORG, OTHER_TEAM, TEAM, FakeLinear
from tests.hermes_cli.test_kanban_linear_transport import _rid
from tests.hermes_cli.test_kanban_linear_w5 import _inject
from tests.waiting import wait_until

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="fcntl board sync lock")
REPLY_S, PROCESS_START_S = 0.25, 1.0
BUILD = lt.build


def _cli(*argv: str) -> int:
    wrap = argparse.ArgumentParser(prog="hermes", add_help=False)
    parser = kc.build_parser(wrap.add_subparsers(dest="_top"))
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        return kc.kanban_command(parser.parse_args(list(argv)))


def _config(boards: dict) -> None:
    lines = ["kanban:", "  backend:", "    boards:", *(f"      {b}: linear" for b in boards), "  linear:", "    boards:"]
    for board, team in boards.items():
        lines += [f"      {board}:", f"        namespace: ns-{board}", f"        team_id: {team}",
                  f"        workspace_id: {ORG}", "        send: deferred"]
    (kb.kanban_home() / "config.yaml").write_text("\n".join(lines) + "\n", encoding="utf-8")


class Sync:
    """A started sync: over at ``end`` with ``rc``; ``end`` None never ends by itself."""

    def __init__(self, rig, end, rc) -> None:
        self.rig, self.end, self.rc = rig, end, rc

    def poll(self):
        return self.rc if self.end is not None and self.rig.now >= self.end else None

    def kill(self):
        self.end = self.rig.now


class Rig:
    def __init__(self, tmp_path, monkeypatch, boards: dict) -> None:
        home = tmp_path / "home"
        home.mkdir()
        monkeypatch.setenv("HERMES_HOME", str(home))
        for var in ("HERMES_KANBAN_DB", "HERMES_KANBAN_HOME", "HERMES_KANBAN_BOARD", "HERMES_KANBAN_WORKSPACES_ROOT"):
            monkeypatch.delenv(var, raising=False)
        self.mp, self.now, self.down, self.hang = monkeypatch, 0.0, None, set()
        self.starts, self.asked, self.sync_requests = [], [], 0
        self.fake = FakeLinear()
        self.real = self.fake.post
        self.fake.post = self.post
        _inject(monkeypatch, self.fake)
        monkeypatch.setattr(watch.lc, "http_post", self.no_network)   # what a Watch without the fake would send with
        kb.init_db()
        for board in boards:
            if board != "default":
                kb.create_board(board)
        _config(boards)
        self.syncing = True
        for board in boards:
            assert _cli("--board", board, "linear-sync") == 0   # enrols
        self.syncing, self.sync_requests = False, 0
        (home / "state").mkdir(exist_ok=True)
        monkeypatch.setattr(lq, "now", lambda: 1_800_000_000 + self.now)
        self.watch = watch.Watch(spawn=self.spawn, clock=lambda: self.now, wall=lambda: lq.now())

    def post(self, url, body, headers, timeout):
        if self.syncing:
            self.sync_requests += 1
        else:
            assert json.loads(body)["operationName"] == "IssuesChanged"   # the watch sends nothing else
            self.asked.append(self.now)
            self.now += REPLY_S
        if self.down is not None:
            return self.down()
        return self.real(url, body, headers, timeout)

    def no_network(self, *_args):
        raise AssertionError("a test reached for the real Linear")

    def spawn(self, slug):
        self.starts.append((self.now, slug))
        if slug in self.hang:
            return Sync(self, None, -9)
        self.mp.setattr(lt, "_MEMO", {})   # a new process
        before, self.syncing = self.sync_requests, True
        try:
            rc = _cli("--board", slug, "linear-sync")
        finally:
            self.syncing = False
        return Sync(self, self.now + PROCESS_START_S + REPLY_S * (self.sync_requests - before), rc)

    def run(self, seconds: float, until=None) -> float:
        """Rounds for ``seconds`` or until ``until()`` holds with no sync under way; how long it took."""
        begin = self.now
        while self.now - begin < seconds:
            assert self.watch.step()
            if until is not None and until() and not any(b.sync for b in self.watch.boards.values()):
                break
            self.now += watch.TICK_S
        return self.now - begin

    def write(self, board, fn):
        with kb.connect_closing(board=board) as conn:
            return fn(conn)

    def card(self, board, n=1):
        return self.write(board, lambda c: kb.create_task(c, title=eg.synthetic_text(n, 3), board=board))

    def comment(self, board, card, n):
        self.write(board, lambda c: kb.add_comment(c, card, "lane-a", eg.synthetic_text(n, 4)))

    def confirmed(self, board, *cards) -> bool:
        return self.write(board, lambda c: all(lo.card_state(c, t) == lo.CONFIRMED for t in cards))

    def issue(self, board, card) -> str:
        return self.write(board, lambda c: _rid(c, "card", card))

    def one_quota(self) -> lq.Quota:
        """The watch and every sync share one request quota, as with one login."""
        token = type("Token", (), {"key": "k" * 64, "__call__": lambda self: "token-synthetic"})()
        self.mp.setattr(lt, "build", lambda e, **kw: BUILD(e, post=self.fake.post, token_source=token))
        self.fake.clock, self.watch.post, self.watch.token_source = (lambda: self.now), self.fake.post, token
        return lq.Quota(token)

    def quiet(self) -> None:
        self.run(60)
        self.starts.clear()
        self.asked.clear()


@pytest.fixture
def rig(tmp_path, monkeypatch, all_assignees_spawnable):
    rigs = []

    def make(boards=("default",), team=TEAM):
        rigs.append(Rig(tmp_path, monkeypatch, boards if isinstance(boards, dict) else dict.fromkeys(boards, team)))
        return rigs[-1]
    yield make
    for r in rigs:
        r.watch.close()


def test_a_write_is_confirmed_in_6_s_and_a_persons_edit_is_here_in_15_s(rig):
    r = rig()
    card = r.card("default")
    r.quiet()
    for n in range(4):
        r.run(60 + 2.5 * n)   # another point of the 10 s between two questions each time
        r.comment("default", card, n)
        assert r.run(30, lambda: r.confirmed("default", card)) <= 6
        r.run(60 + 2.5 * n)
        title = f"alpha card {n}"
        r.fake.person_edit(r.issue("default", card), title=title)
        assert r.run(30, lambda: r.write("default", lambda c: kb.get_task(c, card).title) == title) <= 15


def test_a_hanging_sync_delays_no_other_board_and_is_killed_at_its_limit(rig):
    r = rig(("default", "bravo"))
    stuck, card = r.card("default"), r.card("bravo", 2)
    r.quiet()
    r.hang.add("default")
    r.comment("default", stuck, 1)
    r.run(5)
    assert [b for _, b in r.starts] == ["default"]
    for n in range(3):
        r.comment("bravo", card, n)
        assert r.run(30, lambda: r.write("bravo", lambda c: lo.card_state(c, card)) == lo.CONFIRMED) is not None
        r.run(4)
        assert r.confirmed("bravo", card)
        r.run(30)
    r.run(240)
    assert [b for _, b in r.starts].count("default") == 1   # never two for one board
    state = json.loads(watch.state_path("json").read_text(encoding="utf-8"))
    assert state["boards"]["default"]["last_exit"] == watch.TIMED_OUT and not state["boards"]["default"]["running"]
    assert 240 <= state["boards"]["default"]["last_length_s"] <= 241
    assert state["boards"]["bravo"]["last_exit"] == 0


def test_a_hundred_writes_in_a_minute_start_at_most_five_syncs(rig):
    """The echo of the last send starts one more run with nothing to send: it reads what a person changed meanwhile."""
    r = rig()
    card = r.card("default")
    r.quiet()
    begin, n = r.now, 0
    while n < 100:   # one write each 0.6 s
        if r.now - begin >= 0.6 * n:
            r.comment("default", card, n)
            n += 1
        else:
            r.run(watch.TICK_S)
    r.run(60, lambda: r.confirmed("default", card))
    assert len(r.starts) <= 5 and len(r.fake.comments) == 100
    sent, requests = len(r.starts), r.sync_requests
    r.run(120)
    assert len(r.starts) == sent + 1 and r.sync_requests == requests + 2   # Viewer, Issues


def _no_reply():
    raise TimeoutError("synthetic: down")


def _refused():
    return 429, {"retry-after": "150"}, b'{"errors": [{"message": "x", "extensions": {"code": "RATELIMITED"}}]}'


@pytest.mark.parametrize("down,longest_gap", [(_no_reply, 61), (_refused, 151)])
def test_an_outage_pauses_syncs_and_loses_and_doubles_nothing(rig, down, longest_gap):
    r = rig(("default", "bravo"))
    cards = {b: r.card(b) for b in ("default", "bravo")}
    r.quiet()
    r.down = down
    r.run(20)
    r.starts.clear()
    r.asked.clear()
    for n in range(20):
        for b, card in cards.items():
            r.comment(b, card, n)
        r.run(29)
    assert r.starts == [] and json.loads(watch.state_path("json").read_text(encoding="utf-8"))["paused"]
    gaps = [b - a for a, b in zip(r.asked, r.asked[1:])]
    assert max(gaps) <= longest_gap and (down is _no_reply or min(gaps) >= 150), gaps
    r.down = None
    r.run(longest_gap + 10, lambda: all(r.confirmed(b, c) for b, c in cards.items()))
    assert all(r.confirmed(b, c) for b, c in cards.items())
    for b, card in cards.items():
        mine = sorted(c["body"] for c in r.fake.comments.values() if c["issue"] == r.issue(b, card))
        assert mine == sorted(eg.synthetic_text(n, 4) for n in range(20))


def test_a_first_failure_waits_10_s_and_the_next_ones_double_up_to_60_s(rig):
    r = rig()
    r.run(5)
    r.asked.clear()
    r.down = _no_reply
    r.run(300)
    gaps = [round(b - a) for a, b in zip(r.asked, r.asked[1:])]
    assert gaps[:3] == [10, 20, 40] and set(gaps[3:]) <= {60, 61}, gaps


def test_a_refusal_is_shared_with_every_process_both_ways(rig):
    r = rig()
    r.run(1)
    r.watch.token_source = type("Token", (), {"key": "k" * 64, "__call__": lambda self: "token-synthetic"})()
    others = lq.Quota(r.watch.token_source)
    others.refused({"retry-after": "200"})
    r.asked.clear()
    r.run(195)
    assert r.asked == []
    r.down = _refused
    r.run(70)
    assert len(r.asked) == 1 and 140 <= others.wait_until() - r.asked[0] - 1_800_000_000 <= 151


@pytest.mark.parametrize("left,within", [(490, 40), (506, 80)])
def test_a_card_that_a_short_quota_pause_held_back_is_sent_after_it(rig, left, within):
    """A sync needs 510 of 5000 left to send, else it exits 0 with the card unsent. From 490 the next question sees the
    pause; from 506 it is over before that question."""
    r = rig()
    card, quota = r.card("default"), r.one_quota()
    r.quiet()
    r.run(watch.ASK_S, lambda: r.asked)   # the next question is 10 s away
    r.fake.drain(left)
    r.comment("default", card, 1)
    r.run(9, lambda: r.starts)
    row = json.loads(watch.state_path("json").read_text(encoding="utf-8"))["boards"]["default"]
    assert row["last_exit"] == 0 and not r.confirmed("default", card) and quota.wait_until(lq.SYNC_RESERVE)
    assert r.run(120, lambda: r.confirmed("default", card)) <= within and r.confirmed("default", card)


def test_the_question_leaves_the_reserve_a_sync_leaves(rig):
    r = rig()
    r.one_quota()
    r.quiet()
    r.fake.drain(300)
    r.run(12)   # the question that hears of it
    r.asked.clear()
    r.run(120)
    assert r.asked == [] and json.loads(watch.state_path("json").read_text(encoding="utf-8"))["paused"]
    r.run(60)
    assert r.asked


def test_a_locked_board_counts_as_something_to_send(rig, monkeypatch):
    r = rig()
    card = r.card("default")
    r.quiet()

    def locked(_conn):
        raise sqlite3.OperationalError("database is locked")
    monkeypatch.setattr(watch, "something_to_send", locked)
    r.comment("default", card, 1)
    assert r.run(30, lambda: r.confirmed("default", card)) <= 6 and r.confirmed("default", card)


def test_a_board_that_cannot_be_read_has_no_row(rig):
    r = rig(("default", "bravo"))
    r.card("bravo")
    r.run(30)

    def rows():
        r.run(1)
        return json.loads(watch.state_path("json").read_text(encoding="utf-8"))["boards"]
    assert set(rows()) == {"default", "bravo"}
    path = kb.kanban_db_path("bravo")
    path.rename(path.with_name("away"))
    assert set(rows()) == {"default"}
    path.with_name("away").rename(path)
    assert rows()["bravo"]["last_exit"] == 0


def test_seven_idle_boards_ask_360_times_an_hour_and_start_no_sync(rig):
    """With the tick's full check (2 requests a board, at most 6 an hour: hermes-home) that is 360 + 84 = 444."""
    r = rig({"default": OTHER_TEAM, **{f"board-{n}": TEAM for n in range(6)}})
    for b in r.watch.boards or ("default", "board-0"):
        r.card(b)
    r.quiet()
    r.sync_requests = 0
    r.run(3600)
    assert r.starts == [] and r.sync_requests == 0 and len(r.asked) <= 360


def test_a_changed_issue_starts_its_own_board_and_an_unknown_one_every_board_of_its_team_once(rig):
    r = rig({"default": OTHER_TEAM, "bravo": TEAM, "charlie": TEAM})
    card = r.card("bravo")
    r.quiet()
    r.fake.person_edit(r.issue("bravo", card), title="alpha card two")
    r.run(60)
    assert [b for _, b in r.starts] == ["bravo"]
    r.starts.clear()
    native = "1a2b3c4d-5e6f-4a7b-8c9d-0e1f2a3b4c5d"
    r.fake._IssueCreate({"input": {"id": native, "title": "native", "description": "", "priority": 0,
                                   "stateId": "state-triage", "teamId": TEAM}})
    r.run(120)
    assert sorted(b for _, b in r.starts) == ["bravo", "charlie"]


def test_more_changes_than_one_page_start_every_board(rig, monkeypatch):
    monkeypatch.setattr(watch, "FIRST", 1)
    r = rig(("default", "bravo"))
    cards = [r.card("bravo", n) for n in range(2)]
    r.quiet()
    for card in cards:
        r.fake.person_edit(r.issue("bravo", card), title="alpha card two")
    r.run(12)
    assert sorted({b for _, b in r.starts}) == ["bravo", "default"]


def test_a_write_during_a_run_starts_another_run(rig):
    r = rig()
    card = r.card("default")
    r.quiet()
    r.comment("default", card, 1)
    while not r.starts:
        r.run(0.5)
    r.comment("default", card, 2)   # that run has already read the board
    assert not r.confirmed("default", card)
    r.run(30)
    assert r.confirmed("default", card)


def test_boards_follow_the_config_file_and_an_unreadable_one_changes_nothing(rig, capsys):
    r = rig(("default", "bravo"))
    r.run(2)
    assert set(r.watch.boards) == {"default", "bravo"}
    cfg = kb.kanban_home() / "config.yaml"
    cfg.write_text("kanban: [half", encoding="utf-8")
    r.run(5)
    assert set(r.watch.boards) == {"default", "bravo"}
    assert capsys.readouterr().err.count("config not read") == 1
    _config({"bravo": TEAM})
    r.run(2)
    assert set(r.watch.boards) == {"bravo"}
    cfg.write_text("kanban: {}\n", encoding="utf-8")
    assert r.watch.step() is False


def test_the_state_file_holds_times_and_codes_only(rig):
    r = rig()
    r.card("default")
    r.run(30)
    text = watch.state_path("json").read_text(encoding="utf-8")
    state = json.loads(text)
    assert set(state) == {"heartbeat_at", "pid", "paused", "error", "boards"}
    row = state["boards"]["default"]
    assert set(row) == {"last_start_at", "last_length_s", "last_exit", "last_good_at", "running"}
    assert row["last_exit"] == 0 and row["last_good_at"] == row["last_start_at"] >= 1_800_000_000
    assert "token" not in text and eg.synthetic_text(1, 3) not in text


# --- the verb -------------------------------------------------------------------------------------------------------

def test_the_verb_exits_0_with_no_linear_board_and_sends_nothing(rig, capsys):
    r = rig()
    (kb.kanban_home() / "config.yaml").write_text("kanban: {}\n", encoding="utf-8")
    sent = len(r.fake.http)
    assert _cli("linear-watch") == 0 and len(r.fake.http) == sent
    assert not watch.state_path("json").exists()


def test_the_verb_exits_0_when_off_1_when_one_runs_and_2_without_a_login(rig, monkeypatch, capsys):
    import fcntl
    rig()

    def missing(_entry):
        raise lt.TransportRefused("credentials_missing")
    monkeypatch.setattr(lt, "build", missing)
    assert watch.main() == 2
    assert "missing KANBAN_MIRROR_CLIENT_ID / KANBAN_MIRROR_CLIENT_SECRET" in capsys.readouterr().err
    with open(watch.state_path("lock"), "a", encoding="utf-8") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        assert watch.main() == 1
    watch.state_path("off").touch()
    assert watch.main() == 0


@pytest.mark.parametrize("name", ["kanban-linear-watch.off", "kanban-linear-sync.off"])
def test_either_off_file_ends_the_verb_and_no_sync_starts(rig, monkeypatch, name):
    r = rig()
    card = r.card("default")
    r.quiet()
    off = kb.kanban_home() / "state" / name

    def tick(seconds):
        r.now += seconds
        if len(r.asked) == 3 and not off.exists():
            r.comment("default", card, 1)
            off.touch()
    monkeypatch.setattr(watch, "Watch", lambda: r.watch)
    monkeypatch.setattr(watch.signal, "signal", lambda *_a: None)
    monkeypatch.setattr(watch.time, "sleep", tick)
    assert watch.main() == 0 and len(r.asked) == 3   # it ran, and stopped at the file
    assert watch.main() == 0 and len(r.asked) == 3   # and does not start beside it
    assert r.starts == [] and not r.confirmed("default", card)


def test_a_symlink_at_the_lock_or_the_temp_name_empties_no_other_file(rig, tmp_path, capsys):
    r = rig()
    other = tmp_path / "other"
    other.write_text("kept", encoding="utf-8")
    state = watch.state_path("json")
    state.with_name(f".{state.name}.tmp").symlink_to(other)
    r.run(1)
    assert json.loads(state.read_text(encoding="utf-8"))["pid"] == os.getpid() and not state.is_symlink()
    watch.state_path("lock").symlink_to(other)
    assert watch.main() == 2
    assert "lock not usable" in capsys.readouterr().err
    assert other.read_text(encoding="utf-8") == "kept"


def test_the_verb_is_refused_in_chat_even_to_an_admin(rig):
    rig()
    assert "never ends" in kc.run_slash("linear-watch", chat_admin=True)
    assert "refused" in kc.run_slash("linear-watch", chat_admin=False)


def test_a_sync_is_an_owned_child_and_the_kill_takes_its_whole_group(monkeypatch, tmp_path):
    started = []
    real = watch.pi.spawn_owned
    child = [sys.executable, "-c", "import subprocess, sys; p = subprocess.Popen(['sleep', '60']); "
             f"open({str(tmp_path / 'pid')!r}, 'w').write(str(p.pid)); p.wait()"]


    def spawn_owned(argv, **kw):
        started.append(argv)
        return real(child, **kw)
    monkeypatch.setattr(watch.pi, "spawn_owned", spawn_owned)
    sync = watch.Sync("bravo")
    pgid = sync.proc.pid
    assert started == [[sys.executable, "-P", "-m", "hermes_cli.main", "kanban", "linear-sync", "--board", "bravo"]]
    wait_until(lambda: (tmp_path / "pid").exists() and (tmp_path / "pid").read_text(encoding="utf-8"), timeout=30,
               what="the child started its own child")
    assert os.getpgid(pgid) == pgid != os.getpgid(0) and sync.poll() is None
    sync.kill()

    def group_gone():
        try:
            os.killpg(pgid, 0)
        except (ProcessLookupError, PermissionError):
            return True
        return False
    assert wait_until(lambda: sync.poll() == -9 and group_gone(), timeout=30, what="the whole group ended")
