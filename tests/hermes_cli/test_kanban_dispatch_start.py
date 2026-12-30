"""One tick's pool starts run host by host at once, and each stays booked, refunded and single (t_d5adfc2f).

The dispatcher's own spawn is replaced by a fake for the whole module, so no test starts a real worker; the
tests that need the default path pass no ``spawn_fn``, as the gateway does.
"""

from __future__ import annotations

import dataclasses
import json
import sqlite3
import threading
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import kanban_tick_steps as kts
from hermes_cli import kanban_worker_pool as kwp


@pytest.fixture
def kanban_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    monkeypatch.setattr(kbd, "_system_memory_sample", lambda: {}, raising=False)
    monkeypatch.setattr("hermes_cli.profiles.profile_exists", lambda name: True, raising=False)
    (home / "profiles" / "alpha").mkdir(parents=True, exist_ok=True)
    with kb.connect_closing():
        kb.create_board(slug="default", name="Test")
    return home


def _host(name, slots=1, priority=0):
    return kwp.PoolHost(name=name, ssh_host=name, ssh_user=kwp.SSH_USER, slots=slots, capacity_pct=0.8,
                        absence="required", profiles=("alpha",), state="active", enabled=True, priority=priority)


def _plan(*hosts):
    p = kwp.plan(list(hosts), {}, probe=lambda h: (1.0, 16))
    p.config, p.band, p.spill_reason = dataclasses.replace(p.config, ssh_skills=frozenset()), "paused", "load"
    return p


def _make(conn, n):
    return [kb.create_task(conn, title=f"card-{i}", assignee="alpha") for i in range(n)]


def _tick(conn, plan, **kw):
    kw.setdefault("max_spawn", 64)
    return kbd.dispatch_once(conn, spawn_paused="test", spawn_limit=0, spillover=plan,
                             reconcile_orphans=False, **kw)


def _status(conn, ids):
    marks = ",".join("?" * len(ids))
    return {r["id"]: r["status"] for r in conn.execute(f"SELECT id, status FROM tasks WHERE id IN ({marks})", ids)}


class Starts:
    """The fake spawn: records each start, and can hold every start until ``together`` of them are in flight."""

    def __init__(self, monkeypatch, *, together=0, fail=(), before=None):
        self.calls: list = []
        self.live: list = []        # starts that returned a worker
        self.threads: set = set()
        self.fail = set(fail)
        self.before = before        # an Event each start waits for (20 s at most) before it ends
        self._gate = threading.Barrier(together, timeout=20) if together else None
        monkeypatch.setattr(kbd, "_default_spawn", self)

    def __call__(self, task, workspace, *, board=None, placement=None):
        self.calls.append((task.id, placement.name if placement else None))
        self.threads.add(threading.get_ident())
        with kts.step("spawn/remote_workspace"):    # the real spawn times its waits as sub-steps of the tick
            pass
        if self._gate is not None:
            self._gate.wait()
        if self.before is not None:
            self.before.wait(20)
        if placement.name in self.fail:
            raise kbd._kb._kwh.RemoteHostUnreachable(placement.name, f"ssh to {placement.name}: rc 255")
        if task.id in self.fail:
            raise RuntimeError(f"worker host {placement.name}: mkdir failed")
        self.live.append(task.id)
        return 4242


def test_starts_on_different_hosts_are_in_flight_together(kanban_home, monkeypatch):
    """Each start waits until all three are in flight: started one after the other, none of them would start."""
    starts = Starts(monkeypatch, together=3)
    plan = _plan(_host("a-box"), _host("b-box", priority=1), _host("c-box", priority=2))
    with kb.connect_closing() as conn:
        ids = _make(conn, 3)
        res = _tick(conn, plan)
        assert sorted(s[0] for s in res.spawned) == sorted(ids) and len(starts.calls) == 3
        assert res.spawn_failed == []
        assert sorted(host for _tid, host in res.placed) == ["a-box", "b-box", "c-box"]
        assert set(_status(conn, ids).values()) == {"running"}
        placed = conn.execute("SELECT COUNT(*) FROM task_events WHERE kind=?", (kbd._kb._kwh.PLACED_EVENT,))
        assert placed.fetchone()[0] == 3


def test_each_start_records_the_plan_as_it_was_at_its_own_take(kanban_home, monkeypatch):
    """A start made at once saw the pool right after its own take; a start that waited records the same."""
    from hermes_cli.kanban_placement_reasons import PLACEMENT_EVENT, kind_marks, kind_names
    Starts(monkeypatch, together=3)
    plan = _plan(_host("a-box"), _host("b-box", priority=1), _host("c-box", priority=2))
    with kb.connect_closing() as conn:
        _make(conn, 3)
        res = _tick(conn, plan)
        free = {r["task_id"]: json.loads(r["payload"])["pool_free_at_spawn"] for r in conn.execute(
            f"SELECT task_id, payload FROM task_events WHERE kind IN ({kind_marks(PLACEMENT_EVENT)})",
            kind_names(PLACEMENT_EVENT))}
    assert [free[s[0]] for s in res.spawned] == [2, 1, 0]


def test_one_hosts_starts_keep_claim_order_and_the_result_is_in_claim_order(kanban_home, monkeypatch):
    starts = Starts(monkeypatch)
    plan = _plan(_host("a-box", slots=3), _host("b-box", slots=3, priority=1))
    with kb.connect_closing() as conn:
        ids = _make(conn, 6)
        res = _tick(conn, plan)
    claim_order = [s[0] for s in res.spawned]
    assert sorted(claim_order) == sorted(ids) and [tid for tid, _h in res.placed] == claim_order
    for host in ("a-box", "b-box"):
        on_host = [tid for tid, h in res.placed if h == host]
        assert [tid for tid, h in starts.calls if h == host] == on_host


def test_a_start_that_fails_gives_its_slot_back_and_its_card_is_ready_again(kanban_home, monkeypatch):
    plan = _plan(_host("a-box"), _host("b-box", priority=1))
    with kb.connect_closing() as conn:
        bad, good = _make(conn, 2)
        Starts(monkeypatch, together=2, fail={bad})
        res = _tick(conn, plan)
        assert res.spawn_failed == [bad] and [s[0] for s in res.spawned] == [good]
        assert _status(conn, [bad, good]) == {bad: "ready", good: "running"}
        bad_host = next(h for h in ("a-box", "b-box") if h != res.placed[0][1])
        assert plan.slots[bad_host] == 1 and plan.slots[res.placed[0][1]] == 0


def test_a_second_tick_starts_no_card_a_second_time(kanban_home, monkeypatch):
    starts = Starts(monkeypatch, together=2)
    with kb.connect_closing() as conn:
        ids = _make(conn, 2)
        _tick(conn, _plan(_host("a-box"), _host("b-box", priority=1)))
        starts._gate = None
        again = _tick(conn, _plan(_host("a-box"), _host("b-box", priority=1)))
    assert again.spawned == [] and sorted(tid for tid, _h in starts.calls) == sorted(ids)


def test_a_tick_that_raises_after_claiming_still_starts_what_it_claimed(kanban_home, monkeypatch):
    """Two cards are claimed and booked when the third row's decision raises: both still start."""
    starts = Starts(monkeypatch, together=2)
    real_claim, seen = kb.claim_task, []

    def claim(conn, task_id, *a, **kw):
        seen.append(task_id)
        if len(seen) == 3:
            raise RuntimeError("board fault on the third claim")
        return real_claim(conn, task_id, *a, **kw)

    monkeypatch.setattr(kb, "claim_task", claim)
    plan = _plan(_host("a-box"), _host("b-box", priority=1), _host("c-box", priority=2))
    with kb.connect_closing() as conn:
        ids = _make(conn, 3)
        with pytest.raises(RuntimeError, match="third claim"):
            _tick(conn, plan)
        status = _status(conn, ids)
    assert sorted(tid for tid, _h in starts.calls) == sorted(seen[:2])
    assert [status[t] for t in seen[:2]] == ["running", "running"] and status[seen[2]] == "ready"


def test_a_callers_own_spawn_fn_is_called_on_the_calling_thread_one_at_a_time(kanban_home):
    threads, order = set(), []

    def spawn(task, workspace, *, board=None, placement=None):
        threads.add(threading.get_ident())
        order.append(task.id)
        return 4242

    plan = _plan(_host("a-box"), _host("b-box", priority=1), _host("c-box", priority=2))
    with kb.connect_closing() as conn:
        _make(conn, 3)
        res = _tick(conn, plan, spawn_fn=spawn)
    assert threads == {threading.get_ident()} and order == [s[0] for s in res.spawned] and len(order) == 3


def test_the_ticks_steps_carry_what_its_start_threads_timed_and_what_release_spent(kanban_home, monkeypatch):
    starts = Starts(monkeypatch, together=2)
    with kb.connect_closing() as conn:
        _make(conn, 2)
        res = _tick(conn, _plan(_host("a-box"), _host("b-box", priority=1)))
    assert len(starts.threads) == 2 and threading.get_ident() not in starts.threads
    assert "spawn/remote_workspace" in res.steps_ms
    parts = [res.steps_ms[f"release_resources/{name}"] for name in ("door_lifecycle", "owed_release", "resource_release")]
    assert sum(parts) <= res.steps_ms["release_resources"]


def test_a_start_is_in_flight_while_the_tick_decides_its_next_row(kanban_home, monkeypatch):
    """The first card's start does not wait for the tick to finish deciding: the second claim sees it begun."""
    starts = Starts(monkeypatch)
    begun, real_claim, seen = threading.Event(), kb.claim_task, []
    real_call = starts.__call__

    def spawn(task, workspace, **kw):
        begun.set()
        return real_call(task, workspace, **kw)

    def claim(conn, task_id, *a, **kw):
        if seen:
            assert begun.wait(20), "the second row was claimed before the first start began"
        seen.append(task_id)
        return real_claim(conn, task_id, *a, **kw)

    monkeypatch.setattr(kbd, "_default_spawn", spawn)
    monkeypatch.setattr(kb, "claim_task", claim)
    with kb.connect_closing() as conn:
        ids = _make(conn, 2)
        res = _tick(conn, _plan(_host("a-box"), _host("b-box", priority=1)))
    assert sorted(s[0] for s in res.spawned) == sorted(ids) and len(seen) == 2


def _failures(conn, ids):
    marks = ",".join("?" * len(ids))
    got = dict(conn.execute(f"SELECT id, consecutive_failures FROM tasks WHERE id IN ({marks})", ids).fetchall())
    return [got[i] for i in ids]


def test_a_host_whose_start_fails_starts_no_more_and_its_other_cards_start_elsewhere_in_the_tick(
        kanban_home, monkeypatch):
    """Three cards are handed to the first host before its first start has failed. One start is made there;
    the two behind it go back uncharged and start on the other host in the same tick."""
    monkeypatch.setattr(kwp, "_host_faults", {}, raising=False)
    all_claimed, real_claim, seen = threading.Event(), kb.claim_task, []

    def claim(conn, task_id, *a, **kw):
        seen.append(task_id)
        if len(seen) == 3:
            all_claimed.set()
        return real_claim(conn, task_id, *a, **kw)

    monkeypatch.setattr(kb, "claim_task", claim)
    starts = Starts(monkeypatch, fail={"a-box"}, before=all_claimed)
    plan = _plan(_host("a-box", slots=3), _host("b-box", slots=3, priority=1))
    with kb.connect_closing() as conn:
        ids = _make(conn, 3)
        res = _tick(conn, plan)
        assert [h for _tid, h in starts.calls].count("a-box") == 1
        assert len(res.spawn_failed) == 1 and sorted(h for _tid, h in res.placed) == ["b-box", "b-box"]
        assert sorted(_status(conn, ids).values()) == ["ready", "running", "running"]
        assert _failures(conn, ids) == [0, 0, 0]
        assert plan.slots == {"a-box": 3, "b-box": 1}


def test_a_hand_back_the_board_refuses_once_is_made_again_in_the_tick(kanban_home, monkeypatch):
    """The host's first start fails; handing the first of the two cards behind it back meets a locked board.
    Neither card may stay claimed with no worker until the claim TTL: both start on the other host."""
    from hermes_cli import kanban_priority_door as door
    monkeypatch.setattr(kwp, "_host_faults", {}, raising=False)
    all_claimed, real_claim, seen = threading.Event(), kb.claim_task, []
    real_defer, refused = door.defer, []

    def claim(conn, task_id, *a, **kw):
        seen.append(task_id)
        if len(seen) == 3:
            all_claimed.set()
        return real_claim(conn, task_id, *a, **kw)

    def defer(conn, task, reason=None):
        if not refused:
            refused.append(task.id)
            raise sqlite3.OperationalError("database is locked")
        return real_defer(conn, task, reason)

    monkeypatch.setattr(kb, "claim_task", claim)
    monkeypatch.setattr(door, "defer", defer)
    Starts(monkeypatch, fail={"a-box"}, before=all_claimed)
    plan = _plan(_host("a-box", slots=3), _host("b-box", slots=3, priority=1))
    with kb.connect_closing() as conn:
        ids = _make(conn, 3)
        res = _tick(conn, plan)
        assert len(refused) == 1 and sorted(h for _tid, h in res.placed) == ["b-box", "b-box"]
        assert sorted(_status(conn, ids).values()) == ["ready", "running", "running"]
        assert _failures(conn, ids) == [0, 0, 0] and plan.slots == {"a-box": 3, "b-box": 1}


def test_a_card_ported_to_the_host_that_stopped_gets_no_second_turn_on_another_host(
        kanban_home, tmp_path, monkeypatch):
    """A worktree card is cloned on the first host (it is scratch there now) and waits behind a start that then
    fails on that host. Its clone is on that host only: it is handed back ready and bound there, and is not
    started on the other host, where its workspace would be empty."""
    import subprocess
    from hermes_cli import kanban_worktree_port as kwt
    slug = "ANG-Ventures/hermes-home"
    anchor = tmp_path / "anchor"
    anchor.mkdir()
    for cmd in (["init", "-q", "-b", "main"], ["remote", "add", "origin", f"https://github.com/{slug}.git"]):
        subprocess.run(["git", *cmd], cwd=anchor, check=True, capture_output=True)
    kwt._origin_cache.clear()
    (kanban_home / "fleet").mkdir()
    (kanban_home / "fleet" / kwt.MIRRORS_FILE).write_text(json.dumps({"schema": 1, "repos": {
        slug: {"mirror": "/srv/ci/git-mirrors/hermes-home-mirror.git", "hosts": ["a-box", "b-box"]}}}))
    cloned = []
    monkeypatch.setattr(kwt, "clone_on_host", lambda host, ws, *a, **kw: cloned.append(host.name))
    monkeypatch.setattr(kwp, "_host_faults", {}, raising=False)
    all_claimed, real_claim, seen = threading.Event(), kb.claim_task, []

    def claim(conn, task_id, *a, **kw):
        seen.append(task_id)
        if len(seen) == 2:
            all_claimed.set()
        return real_claim(conn, task_id, *a, **kw)

    monkeypatch.setattr(kb, "claim_task", claim)
    starts = Starts(monkeypatch, fail={"a-box"}, before=all_claimed)
    plan = _plan(_host("a-box", slots=3), _host("b-box", slots=3, priority=1))
    with kb.connect_closing() as conn:
        [first] = _make(conn, 1)
        ported = kb.create_task(conn, title="wt", assignee="alpha", workspace_kind="worktree",
                                workspace_path=str(anchor))
        res = _tick(conn, plan)
        row = conn.execute("SELECT * FROM tasks WHERE id=?", (ported,)).fetchone()
        assert cloned == ["a-box"] and starts.calls == [(first, "a-box")]
        assert res.placed == [] and row["status"] == "ready" and row["consecutive_failures"] == 0
        assert kwt.ported_host(conn, ported, row["workspace_path"]) == "a-box"
        assert res.placement_waits[ported].startswith("bind_host:a-box")
        assert plan.slots == {"a-box": 3, "b-box": 3}


def test_a_start_that_fails_on_its_card_does_not_stop_its_host(kanban_home, monkeypatch):
    """All three are handed to the one host before the first has failed on its own card: the two behind it
    start there, and none of them is handed back."""
    all_claimed, real_claim, seen = threading.Event(), kb.claim_task, []

    def claim(conn, task_id, *a, **kw):
        seen.append(task_id)
        if len(seen) == 3:
            all_claimed.set()
        return real_claim(conn, task_id, *a, **kw)

    monkeypatch.setattr(kb, "claim_task", claim)
    with kb.connect_closing() as conn:
        ids = _make(conn, 3)
        starts = Starts(monkeypatch, fail={ids[0]}, before=all_claimed)
        res = _tick(conn, _plan(_host("a-box", slots=3)))
        assert res.spawn_failed == [ids[0]] and sorted(s[0] for s in res.spawned) == sorted(ids[1:])
        assert len(starts.calls) == 3 and len(seen) == 3
        assert _failures(conn, ids) == [1, 0, 0]


def test_a_start_that_fails_gives_its_budget_back_to_the_row_behind_it(kanban_home, monkeypatch):
    """One start allowed in the tick. The first card's start fails, so the second card starts in this tick."""
    plan = _plan(_host("a-box"), _host("b-box", priority=1))
    with kb.connect_closing() as conn:
        bad, good = _make(conn, 2)
        Starts(monkeypatch, fail={bad})
        res = _tick(conn, plan, max_spawn=1)
        assert res.spawn_failed == [bad] and [s[0] for s in res.spawned] == [good]
        assert _status(conn, [bad, good]) == {bad: "ready", good: "running"}


def test_a_start_whose_failure_cannot_be_written_still_gives_its_slot_back(kanban_home, monkeypatch):
    plan = _plan(_host("a-box"), _host("b-box", priority=1))
    real = kbd._record_task_failure

    def record(conn, task_id, *a, **kw):
        if kw.get("outcome") == "spawn_failed":
            raise RuntimeError("the board refused the write")
        return real(conn, task_id, *a, **kw)

    with kb.connect_closing() as conn:
        bad, good = _make(conn, 2)
        Starts(monkeypatch, together=2, fail={bad})
        monkeypatch.setattr(kbd, "_record_task_failure", record)
        with pytest.raises(RuntimeError, match="refused the write"):
            _tick(conn, plan)
        assert _status(conn, [good]) == {good: "running"}
        assert sorted(plan.slots.values()) == [0, 1]


def test_where_the_memory_guard_is_in_force_a_start_is_made_before_the_next_row_is_decided(
        kanban_home, monkeypatch):
    """The guard reads this host's memory: it turns critical once one worker lives, and stops the tick there.
    So the start is made by the tick itself, before it decides its next row."""
    starts = Starts(monkeypatch)
    monkeypatch.setattr(kbd, "fleet_admission_active", lambda: False)
    monkeypatch.setattr(kbd, "_system_memory_sample", lambda: {
        "mem_total_kib": 64 << 20, "mem_available_kib": (1 << 20) if starts.live else (30 << 20)})
    plan = _plan(_host("a-box"), _host("b-box", priority=1), _host("c-box", priority=2))
    with kb.connect_closing() as conn:
        _make(conn, 3)
        res = _tick(conn, plan)
    assert starts.threads == {threading.get_ident()}
    assert len(starts.calls) == 1 and len(res.spawned) == 1 and res.memory_pressure == "critical"


def test_starts_on_several_threads_each_leave_their_unit_in_the_doors_owner_record(kanban_home, monkeypatch):
    """Every thread has read the record before any of them writes it back: no unit may be lost."""
    from hermes_cli import kanban_priority_door as door
    read = threading.Barrier(4, timeout=20)

    class Client:
        class AuthorizeRefused(Exception):
            pass

        class Refused(Exception):
            pass

        def enqueue(self, *a):
            read.wait()
            return {}

    monkeypatch.setattr(door, "need", lambda: (1, 1))
    errors = []

    def one(host, unit):
        try:
            with kb.connect_closing() as conn:
                door.enqueue_here(Client(), conn, host, unit)
        except Exception as exc:  # noqa: BLE001 -- shown by the assert below
            errors.append(exc)

    units = {(f"h{i}", f"unit-{i}") for i in range(4)}
    threads = [threading.Thread(target=one, args=u) for u in sorted(units)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    with kb.connect_closing() as conn:
        assert not errors and door.load_published(conn) == units
