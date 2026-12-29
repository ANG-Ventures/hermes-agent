"""Kanban fan-out brakes: worker-created cards park, boards obey a USD ceiling.

Two independent brakes, one incident (2026-09-22): ~200 human-carded items
became ~730 worked cards / ~$13K in two days because dispatched workers created
310 child cards via ``kanban_create`` and every one of them auto-dispatched.

A. Worker-created cards land in ``kanban.worker_created_status`` (default
   ``triage``) instead of ``ready``, so a human promotes them. The marker for
   "I am a dispatched worker" is the env var ``HERMES_KANBAN_TASK`` — the
   worker's own card id, injected by the dispatcher — NOT the profile name.

B. A board whose 24h worker spend has crossed ``kanban.budget.usd_per_24h``
   stops spawning, writes a pause marker, and pages ONCE per episode.
"""

from __future__ import annotations

import json
import os
import sqlite3
import time
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_dispatch as kbd

pytestmark = pytest.mark.usefixtures("execution_from_env")  # the tests play a worker by its variables


@pytest.fixture
def kanban_home(tmp_path, monkeypatch):
    """Isolated HERMES_HOME with an empty kanban DB."""
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return home


def _fake_spawn_factory(spawns: list):
    def fake_spawn(task, workspace, board=None):
        spawns.append(task.id)
        return 4242
    return fake_spawn


# ---------------------------------------------------------------------------
# SPEC A — worker-created cards park
# ---------------------------------------------------------------------------


def test_worker_env_marker_is_the_dispatched_worker_signal(monkeypatch):
    from hermes_cli import kanban_worker_policy as kwp

    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    assert kwp.is_dispatched_worker() is False
    # A profile name alone must NOT count — Apollo runs as a profile too.
    monkeypatch.setenv("HERMES_PROFILE", "daedalus-opus")
    assert kwp.is_dispatched_worker() is False
    monkeypatch.setenv("HERMES_KANBAN_TASK", "t_deadbeef")
    assert kwp.is_dispatched_worker() is True
    # Blank/whitespace is not a marker.
    monkeypatch.setenv("HERMES_KANBAN_TASK", "   ")
    assert kwp.is_dispatched_worker() is False


def test_configured_worker_created_status_defaults_to_triage(monkeypatch):
    from hermes_cli import kanban_worker_policy as kwp

    monkeypatch.setattr(kwp, "_load_config", lambda: {})
    assert kwp.configured_worker_created_status() == "triage"
    monkeypatch.setattr(
        kwp, "_load_config", lambda: {"kanban": {"worker_created_status": "ready"}}
    )
    assert kwp.configured_worker_created_status() == "ready"
    # A bogus value must not brick creation — fall back to the safe default.
    monkeypatch.setattr(
        kwp, "_load_config", lambda: {"kanban": {"worker_created_status": "nope"}}
    )
    assert kwp.configured_worker_created_status() == "triage"


def test_resolve_park_status_only_parks_worker_default_creates(monkeypatch):
    from hermes_cli import kanban_worker_policy as kwp

    monkeypatch.setattr(kwp, "_load_config", lambda: {})

    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    assert kwp.resolve_park_status(initial_status="running", triage=False) is None

    monkeypatch.setenv("HERMES_KANBAN_TASK", "t_abc12345")
    assert kwp.resolve_park_status(initial_status="running", triage=False) == "triage"
    assert kwp.resolve_park_status(initial_status=None, triage=False) == "triage"
    # An explicit human-ops hold is untouched.
    assert kwp.resolve_park_status(initial_status="blocked", triage=False) is None
    # Already asking for triage — nothing to override.
    assert kwp.resolve_park_status(initial_status="running", triage=True) is None
    # Legacy restore.
    monkeypatch.setattr(
        kwp, "_load_config", lambda: {"kanban": {"worker_created_status": "ready"}}
    )
    assert kwp.resolve_park_status(initial_status="running", triage=False) is None


def test_create_task_forced_status_parks_and_records_event(kanban_home):
    with kb.connect_closing() as conn:
        tid = kb.create_task(
            conn,
            title="parked child",
            assignee="argus",
            forced_status="triage",
        )
        task = kb.get_task(conn, tid)
        assert task is not None
        assert task.status == "triage"
        events = kb.list_events(conn, tid)
        parked = [e for e in events if e.kind == "parked_by_policy"]
        assert parked, [e.kind for e in events]
        assert parked[0].payload["status"] == "triage"
        assert parked[0].payload["knob"] == "kanban.worker_created_status"


def test_kanban_create_tool_parks_worker_created_card(kanban_home, monkeypatch):
    from tools import kanban_tools

    monkeypatch.setenv("HERMES_KANBAN_TASK", "t_parent01")
    monkeypatch.setattr(
        "hermes_cli.kanban_worker_policy._load_config", lambda: {}
    )
    out = json.loads(
        kanban_tools._handle_create({"board": "default", "title": "child from worker", "assignee": "argus"})
    )
    assert out.get("ok") is True, out
    assert out["status"] == "triage", out
    with kb.connect_closing() as conn:
        assert kb.get_task(conn, out["task_id"]).status == "triage"


def test_kanban_create_tool_leaves_non_worker_card_ready(kanban_home, monkeypatch):
    from tools import kanban_tools

    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    monkeypatch.setattr(
        "hermes_cli.kanban_worker_policy._load_config", lambda: {}
    )
    out = json.loads(
        kanban_tools._handle_create({"board": "default", "title": "apollo card", "assignee": "argus"})
    )
    assert out.get("ok") is True, out
    assert out["status"] == "ready", out


def test_cli_create_parks_worker_created_card(kanban_home, monkeypatch):
    from hermes_cli import kanban as kcli

    monkeypatch.setenv("HERMES_KANBAN_TASK", "t_parent02")
    monkeypatch.setattr(
        "hermes_cli.kanban_worker_policy._load_config", lambda: {}
    )
    payload = json.loads(
        kcli.run_slash("--board default create 'cli child' --assignee argus --json")
    )
    assert payload["status"] == "triage", payload


def test_cli_create_non_worker_stays_ready(kanban_home, monkeypatch):
    from hermes_cli import kanban as kcli

    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    monkeypatch.setattr(
        "hermes_cli.kanban_worker_policy._load_config", lambda: {}
    )
    payload = json.loads(
        kcli.run_slash("--board default create 'human card' --assignee argus --json")
    )
    assert payload["status"] == "ready", payload


def test_dispatcher_never_spawns_a_triage_card(kanban_home, all_assignees_spawnable):
    """The park is only a brake if the dispatcher refuses triage cards."""
    spawns: list[str] = []
    with kb.connect_closing() as conn:
        parked = kb.create_task(
            conn, title="parked", assignee="argus", forced_status="triage",
        )
        live = kb.create_task(conn, title="live", assignee="argus")
        res = kbd.dispatch_once(conn, spawn_fn=_fake_spawn_factory(spawns))
    assert parked not in spawns
    assert live in spawns


# ---------------------------------------------------------------------------
# SPEC B — per-board 24h USD ceiling
# ---------------------------------------------------------------------------


def _install_notify(home: Path) -> Path:
    """A notify.py in the sandbox home so the paging path is exercised.

    Without this the page is a deliberate no-op (see
    kanban_budget._notify_script_path): a sandboxed board must never fire a
    real alert about cards that do not exist on the real board.
    """
    scripts = home / "scripts"
    scripts.mkdir(parents=True, exist_ok=True)
    path = scripts / "notify.py"
    path.write_text("raise SystemExit(0)\n", encoding="utf-8")
    return path


def _write_ledger(home: Path, profile: str, rows) -> Path:
    d = home / "profiles" / profile / "blackbox"
    d.mkdir(parents=True, exist_ok=True)
    db = d / "turns.db"
    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS turns "
        "(ts_start INTEGER, cost_usd REAL, user_text TEXT, model TEXT, platform TEXT, chat_id TEXT)"
    )
    conn.executemany(
        "INSERT INTO turns (ts_start, cost_usd, user_text, chat_id, model, platform) "
        "VALUES (?, ?, ?, ?, 'm', 'cli')",
        [(*row, None)[:4] for row in rows],  # (ts, cost, user_text[, chat_id])
    )
    conn.commit()
    conn.close()
    return db


def test_board_spend_sums_only_in_window_cards_of_this_board(kanban_home):
    from hermes_cli import kanban_budget

    now = int(time.time())
    with kb.connect_closing() as conn:
        mine = kb.create_task(conn, title="a", assignee="argus")
        mine2 = kb.create_task(conn, title="b", assignee="argus")
    _write_ledger(
        kanban_home,
        "daedalus-opus",
        [
            (now - 60, 3.0, f"work kanban task {mine}"),
            (now - 120, 2.0, f"work kanban task {mine2}"),
            # Out of window.
            (now - 90000, 100.0, f"work kanban task {mine}"),
            # Another board's card id — not ours.
            (now - 60, 50.0, "work kanban task t_ffffffff"),
            # Not a worker turn at all.
            (now - 60, 7.0, "hello there"),
        ],
    )
    _write_ledger(kanban_home, "argus", [(now - 30, 1.5, f"work kanban task {mine}")])

    spend = kanban_budget.board_spend_usd(
        kb.kanban_db_path(), window_hours=24, home=kanban_home,
    )
    assert spend == pytest.approx(6.5)


def test_board_spend_finds_the_card_by_chat_id_and_reads_text_only_without_one(kanban_home):
    """A pool-host run's row, sent home without text, still names its card in ``chat_id``."""
    from hermes_cli import kanban_budget

    now = int(time.time())
    with kb.connect_closing() as conn:
        mine = kb.create_task(conn, title="a", assignee="argus")
    _write_ledger(
        kanban_home,
        "daedalus-opus",
        [
            (now - 60, 3.0, None, mine),
            (now - 60, 2.0, "", mine),
            # A later turn of the same run: its text is not the kickoff.
            (now - 60, 1.0, "Review the conversation above", mine),
            # No chat id: the kickoff text still names the card.
            (now - 60, 0.5, f"work kanban task {mine}", ""),
            # chat_id wins: a chat that quotes the kickoff is not that card's run.
            (now - 60, 50.0, f"work kanban task {mine}", "1480525090331561984"),
            (now - 60, 70.0, f"work kanban task {mine}", "t_ffffffff"),
        ],
    )
    assert kanban_budget.board_spend_usd(
        kb.kanban_db_path(), window_hours=24, home=kanban_home,
    ) == pytest.approx(6.5)


def test_board_spend_tolerates_missing_and_broken_ledgers(kanban_home):
    from hermes_cli import kanban_budget

    # No profiles dir at all.
    assert kanban_budget.board_spend_usd(
        kb.kanban_db_path(), window_hours=24, home=kanban_home,
    ) == 0.0
    # A file that is not a database.
    d = kanban_home / "profiles" / "broken" / "blackbox"
    d.mkdir(parents=True)
    (d / "turns.db").write_text("not a database", encoding="utf-8")
    assert kanban_budget.board_spend_usd(
        kb.kanban_db_path(), window_hours=24, home=kanban_home,
    ) == 0.0


def test_board_spend_cache_is_computed_once_per_tick(kanban_home, monkeypatch):
    from hermes_cli import kanban_budget

    now = int(time.time())
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="cached", assignee="argus")
    _write_ledger(
        kanban_home, "daedalus-opus", [(now - 60, 2.0, f"work kanban task {tid}")],
    )
    calls: list[int] = []
    real = kanban_budget._sum_ledgers

    def counting(*a, **kw):
        calls.append(1)
        return real(*a, **kw)

    monkeypatch.setattr(kanban_budget, "_sum_ledgers", counting)
    cache: dict = {}
    path = kb.kanban_db_path()
    first = kanban_budget.board_spend_usd(
        path, window_hours=24, home=kanban_home, cache=cache,
    )
    second = kanban_budget.board_spend_usd(
        path, window_hours=24, home=kanban_home, cache=cache,
    )
    assert first == second == pytest.approx(2.0)
    assert len(calls) == 1


def test_ledgers_are_read_once_per_tick_across_DIFFERENT_boards(
    kanban_home, monkeypatch,
):
    """The cache must survive a board boundary, not just a repeated path.

    The sibling test above calls the SAME board db twice, so it passes even
    when the cache is keyed on the board path. Every board on a host has a
    DISTINCT db path, and the expensive work — opening every profile's turn
    ledger — is identical for all of them. Keyed on the board, an N-board host
    re-reads every ledger N times per tick (measured 2026-09-22: 76 boards,
    10 ledgers, 660 opens where the documented intent is 10).

    So: two boards, two ledgers, one tick cache — each ledger opened ONCE.
    """
    from hermes_cli import kanban_budget

    now = int(time.time())
    monkeypatch.delenv("HERMES_KANBAN_DB", raising=False)
    kb.create_board("alpha")
    kb.create_board("beta")
    with kb.connect_closing(board="alpha") as conn:
        a_id = kb.create_task(conn, title="a", assignee="argus")
    with kb.connect_closing(board="beta") as conn:
        b_id = kb.create_task(conn, title="b", assignee="argus")

    _write_ledger(
        kanban_home, "daedalus-opus", [(now - 60, 2.0, f"work kanban task {a_id}")],
    )
    _write_ledger(
        kanban_home, "argus", [(now - 60, 5.0, f"work kanban task {b_id}")],
    )

    a_path = kb.kanban_db_path(board="alpha")
    b_path = kb.kanban_db_path(board="beta")
    assert a_path != b_path, "boards must have distinct db paths for this test"

    opened: list[str] = []
    real = kanban_budget._ledger_card_costs

    def counting(ledger, since_ts):
        opened.append(str(ledger))
        return real(ledger, since_ts)

    monkeypatch.setattr(kanban_budget, "_ledger_card_costs", counting)

    cache: dict = {}
    a_spend = kanban_budget.board_spend_usd(
        a_path, window_hours=24, home=kanban_home, cache=cache,
    )
    b_spend = kanban_budget.board_spend_usd(
        b_path, window_hours=24, home=kanban_home, cache=cache,
    )

    # Values unchanged: this is a pure caching change, each board still sees
    # only its own cards' cost.
    assert a_spend == pytest.approx(2.0)
    assert b_spend == pytest.approx(5.0)
    # 2 ledgers, 2 boards, 2 opens — not 4. This is the assertion that fails
    # when the ledger sum is keyed on the board db path.
    assert len(opened) == 2, opened
    assert len(set(opened)) == 2

    # And the cached arm agrees with the uncached one, board for board.
    assert a_spend == pytest.approx(
        kanban_budget.board_spend_usd(a_path, window_hours=24, home=kanban_home)
    )
    assert b_spend == pytest.approx(
        kanban_budget.board_spend_usd(b_path, window_hours=24, home=kanban_home)
    )

    # A second tick with a clock that ADVANCES between boards must still open
    # each ledger once: the window start is pinned for the life of the cache.
    # Unpinned, each board derives its own since_ts and misses the cache — the
    # same 76x re-read, just via the timestamp instead of the path.
    ticks = [now]

    def advancing_clock():
        ticks[0] += 1
        return ticks[0]

    monkeypatch.setattr(kanban_budget.time, "time", advancing_clock)
    opened.clear()
    cache2: dict = {}
    assert kanban_budget.board_spend_usd(
        a_path, window_hours=24, home=kanban_home, cache=cache2,
    ) == pytest.approx(2.0)
    assert kanban_budget.board_spend_usd(
        b_path, window_hours=24, home=kanban_home, cache=cache2,
    ) == pytest.approx(5.0)
    assert len(opened) == 2, opened


def test_dispatch_skips_spawn_over_ceiling_and_pages_once(
    kanban_home, monkeypatch, all_assignees_spawnable,
):
    from hermes_cli import kanban_budget

    now = int(time.time())
    spawns: list[str] = []
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="expensive", assignee="argus")
    _write_ledger(
        kanban_home, "daedalus-opus", [(now - 60, 25.0, f"work kanban task {tid}")],
    )
    monkeypatch.setattr(
        kanban_budget, "_load_config",
        lambda: {"kanban": {"budget": {"usd_per_24h": 10.0}}},
    )
    _install_notify(kanban_home)
    sent: list[list[str]] = []
    monkeypatch.setattr(kanban_budget, "_run_notify", lambda argv, **kw: sent.append(argv))

    with kb.connect_closing() as conn:
        res1 = kbd.dispatch_once(conn, spawn_fn=_fake_spawn_factory(spawns))
        res2 = kbd.dispatch_once(conn, spawn_fn=_fake_spawn_factory(spawns))

    assert spawns == []
    assert res1.budget_paused is True
    assert res2.budget_paused is True
    marker = kb.board_state_dir(kb.DEFAULT_BOARD) / ".budget_paused.json"
    assert marker.exists()
    data = json.loads(marker.read_text(encoding="utf-8"))
    assert data["ceiling"] == 10.0
    assert data["spend"] == pytest.approx(25.0)
    assert "since" in data
    # Exactly ONE page for the whole pause episode, not one per tick.
    assert len(sent) == 1, sent
    assert any("expensive" not in a for a in sent[0])


def test_dispatch_tick_reads_ledgers_once_across_boards(
    kanban_home, monkeypatch, all_assignees_spawnable,
):
    """AC4: the dispatcher's per-tick budget_cache now actually dedupes.

    gateway/kanban_watchers.py builds ONE budget_cache per tick and threads it
    through dispatch_once for every board. That caller was always correct; the
    cache key defeated it. Exercise the real dispatch path over two boards with
    one tick cache and count ledger opens.
    """
    from hermes_cli import kanban_budget

    now = int(time.time())
    monkeypatch.delenv("HERMES_KANBAN_DB", raising=False)
    kb.create_board("alpha")
    kb.create_board("beta")
    with kb.connect_closing(board="alpha") as conn:
        a_id = kb.create_task(conn, title="a", assignee="argus")
    with kb.connect_closing(board="beta") as conn:
        b_id = kb.create_task(conn, title="b", assignee="argus")
    _write_ledger(
        kanban_home, "daedalus-opus", [(now - 60, 1.0, f"work kanban task {a_id}")],
    )
    _write_ledger(
        kanban_home, "argus", [(now - 60, 1.0, f"work kanban task {b_id}")],
    )
    monkeypatch.setattr(
        kanban_budget, "_load_config",
        lambda: {"kanban": {"budget": {"usd_per_24h": 100.0}}},
    )
    monkeypatch.setattr(kanban_budget, "_run_notify", lambda argv, **kw: None)

    opened: list[str] = []
    real = kanban_budget._ledger_card_costs

    def counting(ledger, since_ts):
        opened.append(str(ledger))
        return real(ledger, since_ts)

    monkeypatch.setattr(kanban_budget, "_ledger_card_costs", counting)

    spawns: list[str] = []
    budget_cache: dict = {}
    for slug in ("alpha", "beta"):
        with kb.connect_closing(board=slug) as conn:
            res = kbd.dispatch_once(
                conn,
                board=slug,
                spawn_fn=_fake_spawn_factory(spawns),
                budget_cache=budget_cache,
            )
        assert res.budget_paused is False
    assert sorted(spawns) == sorted([a_id, b_id])
    # 2 ledgers x 2 boards, one tick cache => 2 opens, not 4.
    assert len(opened) == 2, opened


def test_dispatch_spawns_under_ceiling(
    kanban_home, monkeypatch, all_assignees_spawnable,
):
    from hermes_cli import kanban_budget

    now = int(time.time())
    spawns: list[str] = []
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="cheap", assignee="argus")
    _write_ledger(
        kanban_home, "daedalus-opus", [(now - 60, 1.0, f"work kanban task {tid}")],
    )
    monkeypatch.setattr(
        kanban_budget, "_load_config",
        lambda: {"kanban": {"budget": {"usd_per_24h": 10.0}}},
    )
    monkeypatch.setattr(kanban_budget, "_run_notify", lambda argv, **kw: None)
    with kb.connect_closing() as conn:
        res = kbd.dispatch_once(conn, spawn_fn=_fake_spawn_factory(spawns))
    assert res.budget_paused is False
    assert spawns == [tid]


def test_ceiling_unset_is_off(kanban_home, monkeypatch, all_assignees_spawnable):
    from hermes_cli import kanban_budget

    now = int(time.time())
    spawns: list[str] = []
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="unbounded", assignee="argus")
    _write_ledger(
        kanban_home, "daedalus-opus", [(now - 60, 9999.0, f"work kanban task {tid}")],
    )
    monkeypatch.setattr(kanban_budget, "_load_config", lambda: {})
    with kb.connect_closing() as conn:
        res = kbd.dispatch_once(conn, spawn_fn=_fake_spawn_factory(spawns))
    assert res.budget_paused is False
    assert spawns == [tid]


def test_recovery_clears_marker_and_reports_once(
    kanban_home, monkeypatch, all_assignees_spawnable,
):
    from hermes_cli import kanban_budget

    marker = kb.board_state_dir(kb.DEFAULT_BOARD) / ".budget_paused.json"
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(
        json.dumps({"since": 1, "spend": 25.0, "ceiling": 10.0}), encoding="utf-8",
    )
    spawns: list[str] = []
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="recovered", assignee="argus")
    monkeypatch.setattr(
        kanban_budget, "_load_config",
        lambda: {"kanban": {"budget": {"usd_per_24h": 10.0}}},
    )
    _install_notify(kanban_home)
    sent: list[list[str]] = []
    monkeypatch.setattr(kanban_budget, "_run_notify", lambda argv, **kw: sent.append(argv))
    with kb.connect_closing() as conn:
        res = kbd.dispatch_once(conn, spawn_fn=_fake_spawn_factory(spawns))
    assert res.budget_paused is False
    assert not marker.exists()
    assert spawns == [tid]
    assert len(sent) == 1, sent
    assert "--target" in sent[0]


def test_dry_run_never_writes_a_marker_or_pages(
    kanban_home, monkeypatch, all_assignees_spawnable,
):
    """``--dry-run`` is the documented SAFE probe: observe, never mutate.

    A dry run that wrote the pause marker and fired a real page would make the
    one command an operator reaches for during an incident itself an actor.
    """
    from hermes_cli import kanban_budget

    now = int(time.time())
    spawns: list[str] = []
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="probe", assignee="argus")
    _write_ledger(
        kanban_home, "daedalus-opus", [(now - 60, 25.0, f"work kanban task {tid}")],
    )
    monkeypatch.setattr(
        kanban_budget, "_load_config",
        lambda: {"kanban": {"budget": {"usd_per_24h": 10.0}}},
    )
    _install_notify(kanban_home)
    sent: list[list[str]] = []
    monkeypatch.setattr(kanban_budget, "_run_notify", lambda argv, **kw: sent.append(argv))
    with kb.connect_closing() as conn:
        res = kbd.dispatch_once(
            conn, spawn_fn=_fake_spawn_factory(spawns), dry_run=True,
        )
    assert res.budget_paused is False
    assert sent == []
    assert not (kb.board_state_dir(kb.DEFAULT_BOARD) / ".budget_paused.json").exists()


def test_pause_without_a_notify_script_is_a_silent_noop(
    kanban_home, monkeypatch, all_assignees_spawnable,
):
    """A sandbox home has no notify.py — the pause must still hold, silently.

    The board must stop spawning either way; what must NOT happen is a real
    alert about cards that only exist in a test home.
    """
    from hermes_cli import kanban_budget

    now = int(time.time())
    spawns: list[str] = []
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="sandboxed", assignee="argus")
    _write_ledger(
        kanban_home, "daedalus-opus", [(now - 60, 25.0, f"work kanban task {tid}")],
    )
    monkeypatch.setattr(
        kanban_budget, "_load_config",
        lambda: {"kanban": {"budget": {"usd_per_24h": 10.0}}},
    )
    sent: list[list[str]] = []
    monkeypatch.setattr(kanban_budget, "_run_notify", lambda argv, **kw: sent.append(argv))
    assert not (kanban_home / "scripts" / "notify.py").exists()
    with kb.connect_closing() as conn:
        res = kbd.dispatch_once(conn, spawn_fn=_fake_spawn_factory(spawns))
    assert res.budget_paused is True
    assert spawns == []
    assert sent == []


def test_cli_budget_subcommand_is_read_only(kanban_home, monkeypatch):
    from hermes_cli import kanban as kcli
    from hermes_cli import kanban_budget

    now = int(time.time())
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="x", assignee="argus")
    _write_ledger(
        kanban_home, "daedalus-opus", [(now - 60, 4.25, f"work kanban task {tid}")],
    )
    monkeypatch.setattr(
        kanban_budget, "_load_config",
        lambda: {"kanban": {"budget": {"usd_per_24h": 10.0}}},
    )
    out = kcli.run_slash("budget")
    assert "4.25" in out, out
    assert "10.00" in out, out
    # Read-only: no pause marker written by a report.
    assert not (kb.board_state_dir(kb.DEFAULT_BOARD) / ".budget_paused.json").exists()



# ---------------------------------------------------------------------------
# r16 K -- children of an already-ruled parent mint in todo, not triage
# ---------------------------------------------------------------------------


def _r16_worker(monkeypatch, worker_tid, *, default_assignee=""):
    from hermes_cli import kanban_worker_policy as kwp

    monkeypatch.setattr(kwp, "_load_config", lambda: {"kanban": {
        "worker_created_status": "triage", "default_assignee": default_assignee,
    }})
    monkeypatch.setenv("HERMES_KANBAN_TASK", worker_tid)
    return kwp


def _r16_mint(conn, kwp, **kw):
    kw.setdefault("assignee", "daedalus")
    return kb.create_task(
        conn,
        forced_status=kwp.resolve_park_status(initial_status="running"),
        **kw,
    )


def _r16_kinds(conn, tid):
    return [r[0] for r in conn.execute(
        "SELECT kind FROM task_events WHERE task_id = ? ORDER BY id", (tid,))]


def _r16_parent(conn, *, status="running", assignee="daedalus"):
    pid = kb.create_task(conn, title="ruled parent", assignee=assignee)
    if status == "running":
        kb.claim_task(conn, pid)
    elif status == "todo":
        conn.execute("UPDATE tasks SET status='todo' WHERE id=?", (pid,))
        conn.commit()
    return pid


def test_r16_child_of_running_parent_mints_todo_on_parent_lane(kanban_home, monkeypatch):
    conn = kb.connect()
    try:
        parent = _r16_parent(conn, assignee="daedalus-opus")
        kwp = _r16_worker(monkeypatch, parent)
        cid = _r16_mint(conn, kwp, title="W4a split", assignee="apollo",
                        parents=(parent,), parents_kind="derived-from")
        child = kb.get_task(conn, cid)
        # todo (derived-from => recompute may already have promoted to ready);
        # the point is: NOT triage, and on the parent's lane, not 'apollo'.
        assert child.status in {"todo", "ready"}
        assert child.assignee == "daedalus-opus"
        kinds = _r16_kinds(conn, cid)
        assert kwp.RULED_MINT_EVENT in kinds
        assert "assignee_remapped" in kinds
        assert "parked_by_policy" not in kinds
    finally:
        conn.close()


def test_r16_needs_ruling_line_still_parks_in_triage(kanban_home, monkeypatch):
    conn = kb.connect()
    try:
        parent = _r16_parent(conn)
        kwp = _r16_worker(monkeypatch, parent)
        cid = _r16_mint(conn, kwp, title="scope question",
                        body="context\n\nNEEDS RULING: ship A or B?",
                        parents=(parent,))
        assert kb.get_task(conn, cid).status == "triage"
        kinds = _r16_kinds(conn, cid)
        assert "parked_by_policy" in kinds
        assert kwp.RULED_MINT_EVENT not in kinds
    finally:
        conn.close()


def test_r16_unruled_parent_keeps_the_park(kanban_home, monkeypatch):
    conn = kb.connect()
    try:
        parent = _r16_parent(conn, status="todo")
        kwp = _r16_worker(monkeypatch, "t_someworker")
        cid = _r16_mint(conn, kwp, title="orphan split", parents=(parent,))
        assert kb.get_task(conn, cid).status == "triage"
        # Parentless worker cards park too.
        lone = _r16_mint(conn, kwp, title="no parent")
        assert kb.get_task(conn, lone).status == "triage"
    finally:
        conn.close()


def test_r16_operator_ruling_comment_rules_a_waiting_parent(kanban_home, monkeypatch):
    conn = kb.connect()
    try:
        parent = _r16_parent(conn, status="todo")
        kb.add_comment(conn, parent, "default", "Apollo ruling: split it, go.")
        kwp = _r16_worker(monkeypatch, "t_someworker")
        cid = _r16_mint(conn, kwp, title="split after ruling", parents=(parent,))
        assert kb.get_task(conn, cid).status == "todo"
        # A worker's own comment is not a ruling.
        other = _r16_parent(conn, status="todo")
        kb.add_comment(conn, other, "daedalus", "I think we should split")
        cid2 = _r16_mint(conn, kwp, title="split w/o ruling", parents=(other,))
        assert kb.get_task(conn, cid2).status == "triage"
    finally:
        conn.close()


def test_r16_sibling_chain_inherits_one_worker_ruling(kanban_home, monkeypatch):
    """W4a -> W4b minted by the same worker run: both skip triage."""
    conn = kb.connect()
    try:
        parent = _r16_parent(conn)
        kwp = _r16_worker(monkeypatch, parent)
        w4a = _r16_mint(conn, kwp, title="W4a", parents=(parent,),
                        parents_kind="derived-from")
        w4b = _r16_mint(conn, kwp, title="W4b", parents=(w4a,))
        assert kb.get_task(conn, w4b).status == "todo"
    finally:
        conn.close()


def test_r16_bypass_born_card_children_park_again(kanban_home, monkeypatch):
    """Recursion bound: a card minted by this rule does not confer it on ITS
    own worker's children -- one auto-dispatched generation per ruling."""
    conn = kb.connect()
    try:
        parent = _r16_parent(conn)
        kwp = _r16_worker(monkeypatch, parent)
        child = _r16_mint(conn, kwp, title="gen1", parents=(parent,),
                          parents_kind="derived-from")
        conn.execute("UPDATE tasks SET status='running' WHERE id=?", (child,))
        conn.commit()
        monkeypatch.setenv("HERMES_KANBAN_TASK", child)  # gen1's worker runs
        grand = _r16_mint(conn, kwp, title="gen2", parents=(child,))
        assert kb.get_task(conn, grand).status == "triage"
        # ...unless Apollo/Ace records a ruling on gen1.
        kb.add_comment(conn, child, "apollo", "ruling: gen2 approved")
        grand2 = _r16_mint(conn, kwp, title="gen2 ruled", parents=(child,))
        assert kb.get_task(conn, grand2).status == "todo"
    finally:
        conn.close()


@pytest.mark.parametrize("placeholder", ["apollo", "human:apollo", "human", "default", "aegis"])
def test_r16_worker_placeholder_assignee_lint(kanban_home, monkeypatch, placeholder):
    conn = kb.connect()
    try:
        kwp = _r16_worker(monkeypatch, "t_someworker", default_assignee="")
        with pytest.raises(ValueError, match="kanban.default_assignee"):
            _r16_mint(conn, kwp, title=f"to {placeholder}", assignee=placeholder)
        kwp = _r16_worker(monkeypatch, "t_someworker", default_assignee="daedalus")
        tid = _r16_mint(conn, kwp, title=f"to {placeholder} 2", assignee=placeholder)
        assert kb.get_task(conn, tid).assignee == "daedalus"
        assert "assignee_remapped" in _r16_kinds(conn, tid)
    finally:
        conn.close()


def test_r16_operator_creates_untouched(kanban_home, monkeypatch):
    """No worker marker: 'apollo' assignee + running parent behave as before."""
    from hermes_cli import kanban_worker_policy as kwp

    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    conn = kb.connect()
    try:
        parent = _r16_parent(conn)
        tid = kb.create_task(conn, title="mine", assignee="apollo",
                             parents=(parent,),
                             forced_status=kwp.resolve_park_status(initial_status="running"))
        task = kb.get_task(conn, tid)
        assert task.assignee == "apollo"
        assert task.status == "todo"
        kinds = _r16_kinds(conn, tid)
        assert kwp.RULED_MINT_EVENT not in kinds
        assert "assignee_remapped" not in kinds
    finally:
        conn.close()
