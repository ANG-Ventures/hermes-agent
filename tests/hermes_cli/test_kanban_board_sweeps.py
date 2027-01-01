"""Which boards each kanban sweep visits, and in which order.

One home: the default board, a second one, an archived one, and one whose ``kanban.db`` is missing. A visit is a
database file the sweep opens (an audit hook on ``sqlite3.connect``, so the test does not depend on how the sweep names
a board) or a board it reports. The pinned case is a dispatched worker's: an inherited ``HERMES_KANBAN_DB`` on another
board than most of the sweep, which refuses every open by name.
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import unquote, urlsplit

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import kanban_db_notify as kbn
from hermes_cli.kanban_board_ref import swept

_opened: list[str] | None = None


def _hook(event, args):
    if event == "sqlite3.connect" and _opened is not None:
        _opened.append(os.fsdecode(args[0]))


sys.addaudithook(_hook)     # cannot be removed: inert while ``_opened`` is None


class Boards:
    def __init__(self, home: Path):
        self.home = home
        self.paths = {s: kb._board_db_path_ignoring_pin(s) for s in ("default", "gone", "old", "second")}
        self.card = ""

    def name(self, file: str) -> str | None:
        path = Path(unquote(urlsplit(file).path)) if file.startswith("file:") else Path(file)
        return next((s for s, p in self.paths.items() if p.resolve() == path.resolve()), None)

    @contextlib.contextmanager
    def visits(self):
        """The boards opened in the block: each once, by its first open."""
        global _opened
        seen: list[str] = []
        _opened = raw = []
        try:
            yield seen
        finally:
            _opened = None
            seen.extend(dict.fromkeys(filter(None, map(self.name, raw))))

    def of(self, conn) -> str | None:
        return self.name(conn.execute("PRAGMA database_list").fetchone()[2])


@pytest.fixture(params=["unpinned", "pinned"])
def boards(request, tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    for key in [k for k in os.environ if k.startswith("HERMES_KANBAN")]:
        monkeypatch.delenv(key)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db(board="default")
    for slug in ("second", "old"):
        kb.create_board(slug)
    kb.write_board_metadata("old", archived=True)
    kb.write_board_metadata("gone")
    b = Boards(home)
    b.pinned = request.param == "pinned"
    for slug in ("default", "second", "old"):
        with kb.connect_closing(board=slug) as conn:
            card = kb.create_task(conn, title=f"card of {slug}", assignee="default")
            kbn.add_notify_sub(conn, task_id=card, platform="discord", chat_id="c1", chat_type="group")
            kb.complete_task(conn, card, result="done")
        if slug == "second":
            b.card = card
    if b.pinned:
        pin = b.paths["second"]
        monkeypatch.setenv("HERMES_KANBAN_DB", str(pin))
        monkeypatch.setattr(kb, "_PIN_AT_IMPORT", str(pin))
        monkeypatch.setattr(kb, "_HERMES_HOME_AT_IMPORT", str(tmp_path / "dispatcher-home"))
        with pytest.raises(kb.KanbanPinDivergenceError):
            kb.connect(board="default")
    return b


LIVE = ["default", "gone", "second"]
ONE = ["second"]


def test_kanban_db_boards(boards):
    for archived, listed in ((False, LIVE), (True, ["default", "gone", "old", "second"])):
        rows = kb.list_boards(include_archived=archived)
        assert [r["slug"] for r in rows] == listed
        assert [boards.name(r["db_path"]) for r in rows] == (ONE * len(listed) if boards.pinned else listed)
    assert [r["slug"] for r in kb.sweep_boards()] == LIVE


def test_archiving_leaves_its_tombstone_under_a_pin_on_another_board(boards):
    assert kb.remove_board("gone")["action"] == "archived"
    meta = json.loads((kb.board_dir("gone") / "board.json").read_text(encoding="utf-8"))
    assert meta["archived"] is True and "db_path" not in meta


def test_kanban_board_registry(boards):
    from hermes_cli.kanban_db_board_registry import locate

    with boards.visits() as seen:
        assert kb.board_of_task(boards.card) == "second"
    assert seen == ["default", "second"]
    assert kb.board_named_by_pin(str(boards.paths["old"])) == "old"
    assert locate(boards.card) == ("second", str(boards.paths["second"]))
    for slug in ("default", "second", "old"):
        with kbc.connect_closing(boards.paths[slug], readonly=True) as conn:
            assert kb.board_for_conn(conn) == slug


def test_kanban_db_counts(boards):
    with boards.visits() as seen:
        counts = kb.count_running_by_placement(kb.sweep_boards())
    assert seen == (ONE if boards.pinned else LIVE)
    assert list(counts) == (["default"] if boards.pinned else LIVE)
    with boards.visits() as seen:
        assert kb._scan_running_tasks(set()) == (0, 1 if boards.pinned else 3)
    assert seen == (ONE if boards.pinned else LIVE)


def test_kanban_budget(boards):
    from hermes_cli.kanban_budget import board_budget_report

    with boards.visits() as seen:
        rows = board_budget_report()
    assert [(r["board"], r["error"]) for r in rows] == [(s, None) for s in LIVE]
    assert seen == (ONE if boards.pinned else ["default", "second"])
    assert [r["board"] for r in board_budget_report("second")] == ["second"]


@pytest.mark.parametrize("module, reader", [("kanban_identity", "_worker_rows"),
                                            ("kanban_work_obligations", "_live_run_rows")])
def test_worker_ancestry(boards, module, reader):
    import importlib

    read = getattr(importlib.import_module(f"hermes_cli.{module}"), reader)
    with boards.visits() as seen:
        _rows, complete = read([os.getpid()])
    assert complete
    assert seen == ["default", "second"]     # every live board's own file, whatever the pin


def test_kanban_needs_you(boards):
    from hermes_cli.kanban_needs_you import _cards

    unread: list[str] = []
    with boards.visits() as seen:
        _cards("default", unread)
    assert unread == []
    assert seen == (ONE if boards.pinned else ["default", "second"])


def test_kanban_ops(boards):
    from hermes_cli.kanban_ops import _recent_local_starts

    with boards.visits() as seen:
        _recent_local_starts(0)
    assert seen == (ONE if boards.pinned else LIVE)


def test_kanban_placement_view(boards):
    from hermes_cli.kanban_placement_view import live_boards

    assert live_boards() == [(s, boards.paths[s]) for s in LIVE]


def test_kanban_wakes(boards):
    from hermes_cli.kanban_wakes import _pending_rows

    with boards.visits() as seen:
        assert _pending_rows("default") == {"rows": [], "unread": []}
    assert seen == (ONE if boards.pinned else ["default", "second"])


@pytest.mark.parametrize("dedupe", [False, True])
def test_kanban_notify_repair(boards, capsys, dedupe):
    from hermes_cli.kanban import _cmd_notify_repair

    refused = ["default", "gone"] if dedupe and boards.pinned else []   # --dedupe opens each board by name
    with boards.visits() as seen:
        rc = _cmd_notify_repair(argparse.Namespace(all_boards=True, dedupe=dedupe, json=True, dry_run=True))
    assert rc == bool(refused)
    assert seen == (ONE if boards.pinned else LIVE)
    out = capsys.readouterr()
    if dedupe:
        assert [f["board"] for f in json.loads(out.out)["failed"]] == refused
    else:
        assert out.err == ""
        assert [r["board"] for r in json.loads(out.out)["rows"]] == (LIVE if boards.pinned else ["default", "second"])


def test_kanban_boards_list(boards, capsys):
    from hermes_cli.kanban_boards import _cmd_boards_list

    with boards.visits() as seen:
        assert _cmd_boards_list(argparse.Namespace(all=False, json=True)) == 0
    assert seen == ["default", "second"]
    rows = json.loads(capsys.readouterr().out)
    assert [(r["slug"], boards.name(r["db_path"]), r["total"]) for r in rows] == [
        ("default", "default", 1), ("gone", "gone", 0), ("second", "second", 1)]


def test_dashboard_boards(boards):
    from plugins.kanban.dashboard import plugin_api

    with boards.visits() as seen:
        rows = plugin_api.list_boards(include_archived=False)["boards"]
    assert seen == ["default", "second"]
    assert [(r["slug"], r["total"]) for r in rows] == [("default", 1), ("gone", 0), ("second", 1)]


def test_gateway_notifier(boards):
    from gateway.config import GatewayConfig, Platform
    from gateway.kanban_watchers_notifier import _notifier_collect
    from gateway.run import GatewayRunner

    runner = GatewayRunner.__new__(GatewayRunner)
    runner.adapters = {Platform.DISCORD: SimpleNamespace()}
    runner._profile_adapters = {}
    runner._primary_profile_name = runner._kanban_notifier_profile = "default"
    runner._kanban_dispatcher_lock_handle = object()
    runner.config = GatewayConfig()
    with boards.visits() as seen:
        rows = _notifier_collect(runner, kb, notifier_profile="default", gc_due=True, gc_retention_days=30)
    assert seen == (ONE if boards.pinned else ["default", "second"])
    assert [r["board"] for r in rows] == (["default"] if boards.pinned else ["default", "second"])


def test_gateway_dispatcher_tick(boards, monkeypatch):
    from tests.fork_canaries._kanban_dispatcher_rig import one_dispatcher_tick
    from hermes_cli import config, kanban_decompose, kanban_load_gate

    monkeypatch.setattr(config, "load_config", lambda: {"kanban": {"auto_decompose": True}})
    monkeypatch.setattr(kanban_load_gate.LoadGate, "admit_now", lambda self, **kw: (4, None))
    swept = {"decompose": [], "demand": [], "dispatch": [], "ready": []}
    real_list = kanban_decompose.list_triage_ids

    def triage(*, board):
        with boards.visits() as seen:
            assert real_list(board=board) == []
        swept["decompose"].append((board, *seen))
        return []

    def dispatch(conn, *, board, **_kw):
        assert kb.kanban_db_path(board=board) == boards.paths[boards.of(conn)]  # what dispatch_once resolves by name
        swept["dispatch"].append((board, boards.of(conn)))
        return kb.DispatchResult()

    monkeypatch.setattr(kanban_decompose, "list_triage_ids", triage)
    monkeypatch.setattr(kb, "count_spawnable_demand", lambda conn, **_: swept["demand"].append(boards.of(conn)) or 0)
    monkeypatch.setattr(kbd, "dispatch_once", dispatch)
    monkeypatch.setattr(kbd, "has_spawnable_ready", lambda conn: swept["ready"].append(boards.of(conn)))
    one_dispatcher_tick(monkeypatch)

    files = ONE * 3 if boards.pinned else LIVE
    named = list(zip(LIVE, files))
    assert swept == {"decompose": named, "demand": files, "dispatch": named, "ready": files}


def test_gate_build_outside_the_gateway_tick(boards, tmp_path):
    """The standalone daemon and the one-shot dispatch build the gate with no pin-first scope around it."""
    from gateway import kanban_gate_tick as kgt
    from hermes_cli import kanban_headroom as kh

    builder = kgt.standalone_builder(SimpleNamespace(enabled=True, record_spawns=lambda *a, **k: None), dict)
    once = ONE if boards.pinned else LIVE
    for read in (lambda: kgt.any_ready(kgt.live_boards(), builder._connect),
                 lambda: kgt.out_of_tick_local_starts(kgt.live_boards(), builder._tick_connect, 0, "me"),
                 lambda: builder.publish_demand(kgt.live_boards()),
                 lambda: kh.renew_running(kgt.live_boards(), builder._connect, tmp_path / "ledger.json")):
        with boards.visits() as seen:
            read()
        assert seen == once
        assert builder._unopenable == set()


def test_tui_session_notifications(boards):
    from tui_gateway import server

    slug = "second" if boards.pinned else "default"
    with kb.connect_closing(boards.paths[slug]) as conn:
        for chat in ("parent", "child"):
            card = kb.create_task(conn, title=f"card for {chat}", assignee="default")
            kbn.add_notify_sub(conn, task_id=card, platform="tui", chat_id=chat)
            kb.complete_task(conn, card, result="done")
    session = {"session_key": "parent", "_kanban_stray_keys": ("child",)}
    texts = server._collect_kanban_notifications(session)
    assert sorted(t.rsplit("card for ", 1)[1].split()[0] for t in map(str, texts)) == ["child", "parent"]
    assert session["_kanban_stray_keys"] == ()      # no board was left unreclaimed


def test_tui_poll_survives_a_board_whose_path_cannot_be_resolved(boards):
    from tui_gateway import server

    with kb.connect_closing(board="second") as conn:
        card = kb.create_task(conn, title="healthy", assignee="default")
        kbn.add_notify_sub(conn, task_id=card, platform="tui", chat_id="parent")
        kb.complete_task(conn, card, result="done")
    loop = boards.paths["gone"]
    loop.unlink(missing_ok=True)
    loop.symlink_to(loop)
    texts = server._collect_kanban_notifications({"session_key": "parent", "_kanban_stray_keys": ()})
    assert len(texts) == 1 and card in str(texts[0])


def test_idle_exit(boards):
    from gateway.run_idle_exit import _kanban_busy

    with boards.visits() as seen:
        assert _kanban_busy() is None
    assert seen == (ONE if boards.pinned else ["default", "second"])
    with kb.connect_closing(boards.paths["second"]) as conn:
        kb.create_task(conn, title="due", assignee="default")
    assert _kanban_busy() == f"kanban work on board {'default' if boards.pinned else 'second'}"


@pytest.mark.parametrize("listing", ["listed", "fallback"])
def test_what_the_dispatcher_opens_after_its_tick(boards, monkeypatch, listing):
    """The probes after the tick, and the refusal pages, open the tick's boards by name, outside its pin-first scope.
    A listing that fails leaves the default board (:func:`kanban_db.sweep_boards`)."""
    from gateway import kanban_watchers as kw

    if listing == "fallback":
        def unreadable(**_kw):
            raise OSError("boards/ unreadable")
        monkeypatch.setattr(kb, "list_boards", unreadable)
    slugs = ["default"] if listing == "fallback" else LIVE
    results = [(ref.slug, kb.DispatchResult()) for ref in swept(kb.sweep_boards())]
    once = ONE if boards.pinned else slugs
    for probe in (kw._guard_stuck_cards, kw._needs_input_cards):
        with boards.visits() as seen:
            assert probe(results) == ([], set(slugs))
        assert seen == once
    for pages in (lambda slug: kw._claim_refusal_pages(slug, []), lambda slug: kw._release_refusal_pages(slug, [])):
        with boards.visits() as seen:
            for slug, _result in results:
                pages(slug)
        assert seen == once


def _deferred(board, card):
    from gateway.kanban_wake_defer import PendingWakes, state_path

    return PendingWakes(state_path()).add(
        board=board, sub={"task_id": card, "platform": "discord", "chat_id": "c1"}, sub_profile=None, cursor=0,
        kinds=["completed"], text="t", reason="gate", owner="owner", home_sid=None, session_key="", event_ts=1)


def _fresh_opens():
    """What the notifier opens, in the tick that claimed a delivery or from a record it left, by the name of the board
    it claimed on: ``(id, open(board, card))``."""
    from gateway import kanban_alerts_home, kanban_home_link, kanban_wake_timer
    from gateway import kanban_boomerang_wake as bw
    from gateway import kanban_notify_suppress as ns
    from gateway import kanban_wake_defer as wd
    from gateway import kanban_wake_freshness as fresh

    event = SimpleNamespace(id=1, kind="completed", payload={}, actor_profile=None, actor_session_id=None, created_at=1)

    def alerts_home(b, c):
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(kanban_alerts_home, "enabled", lambda: True)
            mp.setattr(kanban_home_link, "wake_mode", lambda _runner: ("on", True))
            kanban_alerts_home.live_alerts_home(None, None, lambda _sid: None, board=b, task_id=c)

    def released(b, c):
        card = fresh.card_entry(b, c, ["completed"], 1, "t", db_pin=kb.claim_pin())
        fresh.filter_event(SimpleNamespace(text="t", metadata={fresh.META_KEY: json.loads(json.dumps([card]))}))

    def timer_end(b, c):
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(bw, "row_enabled", lambda _row: False)
            asyncio.run(kanban_wake_timer.settle(
                None, {}, board=b, task=SimpleNamespace(id=c), event_id=1, kind="review_requested", event_ts=1,
                disposition=None, home_sid=None))

    def dispatched(b, c):
        class Claimed(bw.BoomerangWakeState):
            def claim(self, key, entry):
                assert entry["status"] == "done"
                return False    # stop before a child starts
        assert not asyncio.run(bw.dispatch(
            None, board=b, task=SimpleNamespace(id=c, title="t"), event_id=1, kind="completed", event_ts=1,
            disposition=SimpleNamespace(verdict="auto", row="review_first_read", mode="fork"), home_sid=None, route={},
            wake_text="t", path="notifier", state=Claimed(kb.kanban_home() / "wakes.json")))

    return {
        "live_kinds": lambda b, c: asyncio.run(fresh.live_kinds(b, c, [event], {1: "completed"})),
        "alerts_home": alerts_home,
        "suppressed": lambda b, c: ns.record_suppressed(b, c, event, "why", "path"),
        "verified_home_sid": lambda b, c: wd.read_verified_home_sid(kb, b, "owner", "sid"),
        "timer_end": timer_end,
        "dispatched": dispatched,
        "deferred": lambda b, c: wd._read_drop_reason(kb, json.loads(json.dumps(_deferred(b, c)))),
        "released": released,
    }


def _claimed(boards):
    """The name the notifier claims on, and a card there: under a pin that name is not the pinned board's."""
    first = next(swept(kb.sweep_boards()))
    with kb.connect_closing(board=first, readonly=True) as conn:
        return first.slug, conn.execute("SELECT id FROM tasks").fetchone()[0]


@pytest.mark.parametrize("name", list(_fresh_opens()))
def test_a_delivery_opens_the_board_it_was_claimed_on(boards, name):
    slug, card = _claimed(boards)
    with boards.visits() as seen:
        _fresh_opens()[name](slug, card)
    assert seen == (ONE if boards.pinned else ["default"])


def _replayed_opens():
    """What a restarted gateway, or a helper that outlived one, opens by a board name from a file."""
    from gateway import kanban_boomerang_wake as bw
    from gateway import kanban_wake_defer as wd
    from gateway import kanban_wake_freshness as fresh

    def entry(board, card):
        return {"board": board, "task_id": card, "delegation_id": "del-1", "key": f"{board}|{card}|1"}

    return {
        "helper_answer": lambda b, c: kbn.write_helper_answer(c, 1, "helper_answer", {}, board=b),
        "wake_card": lambda b, c: kbn.read_wake_card(c, 0, board=b),
        "read_status": lambda b, c: fresh.read_status(b, c),
        "card_snapshot": lambda b, c: bw.card_snapshot(b, c),
        "record_surface": lambda b, c: bw.record_surface(entry(b, c), "a summary"),
        "mark_delivered": lambda b, c: bw._mark_delivered(b, c, "del-1", "turn"),
        "deferred_without_its_pin": lambda b, c: wd._read_drop_reason(
            kb, {"board": b, "task_id": c, "kinds": ["completed"]}),
    }


@pytest.mark.parametrize("name", list(_replayed_opens()))
def test_a_replayed_name_never_opens_the_pinned_board_instead(boards, name):
    """The card is on the pinned board too, as after a copy: a write would land there unnoticed."""
    with boards.visits() as seen:
        if boards.pinned:
            with pytest.raises(kb.KanbanPinDivergenceError):
                _replayed_opens()[name]("default", boards.card)
        else:
            _replayed_opens()[name]("second", boards.card)
    assert seen == ([] if boards.pinned else ["second"])


def test_a_record_claimed_on_another_file_is_refused(boards):
    """Whatever the pin is now, also none: the name would open a board without the card."""
    with boards.visits() as seen:
        with pytest.raises(kb.KanbanPinDivergenceError), kb.claimed_board_resolution(
                {"board": "second", "db_pin": str(boards.paths["old"])}):
            pass
        # The same file under another name for it: nothing to refuse.
        with kb.claimed_board_resolution({"board": "second", "db_pin": str(boards.home / "x" / ".." / "kanban" /
                                                                         "boards" / "second" / "kanban.db")}):
            assert kb.kanban_db_path(board="second") == boards.paths["second"]
    assert seen == []


def test_a_receipt_from_another_computer_is_not_written_on_the_pinned_board(boards):
    """A gateway whose board is here sends the name; the pin is this process's."""
    from gateway.kanban_notify_suppress import home_record_suppressed

    written = home_record_suppressed("default" if boards.pinned else "second", boards.card,
                                     {"id": 1, "kind": "completed"}, "why", "path")
    assert written is not boards.pinned
    with kb.connect_closing(boards.paths["second"], readonly=True) as conn:
        assert ("notify_suppressed" in {e.kind for e in kb.list_events(conn, boards.card)}) is written


def test_a_deferred_wake_waits_while_the_pin_is_another_boards(boards, monkeypatch):
    """Claimed with no pin; the gateway restarts pinned to a board without the card. The wake is not taken for one
    whose card is gone, and fires once its board can be read again."""
    from gateway import kanban_wake_defer as wd

    pin = os.environ.pop("HERMES_KANBAN_DB", None)
    with kb.connect_closing(board="default") as conn:
        card = kb.create_task(conn, title="owed a turn", assignee="default")
        assert kb.block_task(conn, card, reason="which one?", kind="needs_input")
    first = wd.PendingWakes(wd.state_path())
    first.add(board="default", sub={"task_id": card, "platform": "discord", "chat_id": "c1"}, sub_profile=None, cursor=10**6,
              kinds=["blocked"], text="t", reason="gate", owner="owner", home_sid=None, session_key="", event_ts=1)
    first.write()
    if pin:
        monkeypatch.setenv("HERMES_KANBAN_DB", pin)
    runner = SimpleNamespace()
    asked = []
    asyncio.run(wd._fire_due(runner, None, lambda row: asked.append(row["task_id"]) or "gate"))
    assert [row["task_id"] for row in runner._kanban_pending_wakes.rows.values()] == [card]
    assert asked == ([] if boards.pinned else [card])


@pytest.mark.parametrize("repinned", [False, True])
def test_a_deferred_wake_waits_when_its_pin_is_gone(boards, monkeypatch, repinned):
    """Claimed under a pin by the name of another board; the gateway restarts without it, or pinned to that board."""
    from gateway import kanban_wake_defer as wd

    if not boards.pinned:
        pytest.skip("the wake is claimed under a pin")
    with kb.connect_closing(boards.paths["second"]) as conn:
        card = kb.create_task(conn, title="owed a turn", assignee="default")
        assert kb.block_task(conn, card, reason="which one?", kind="needs_input")
    first = wd.PendingWakes(wd.state_path())
    first.add(board="default", sub={"task_id": card, "platform": "discord", "chat_id": "c1"}, sub_profile=None,
              cursor=10**6, kinds=["blocked"], text="t", reason="gate", owner="owner", home_sid=None, session_key="",
              event_ts=1)
    first.write()
    if repinned:
        monkeypatch.setenv("HERMES_KANBAN_DB", str(boards.paths["default"]))
    else:
        monkeypatch.delenv("HERMES_KANBAN_DB")
    runner = SimpleNamespace()
    asyncio.run(wd._fire_due(runner, None, lambda _row: "gate"))
    assert [row["task_id"] for row in runner._kanban_pending_wakes.rows.values()] == [card]


def test_a_deferred_wake_waits_when_its_pin_is_a_symlink_to_another_board_now(boards, monkeypatch):
    """Prism b081b153929f: the pin reads the same and opens another file."""
    from gateway import kanban_wake_defer as wd

    if not boards.pinned:
        pytest.skip("the wake is claimed under a pin")
    link = boards.home / "current.db"
    link.symlink_to(boards.paths["second"])
    monkeypatch.setenv("HERMES_KANBAN_DB", str(link))
    monkeypatch.setattr(kb, "_PIN_AT_IMPORT", str(link))
    with kb.connect_closing(boards.paths["second"]) as conn:
        card = kb.create_task(conn, title="owed a turn", assignee="default")
        assert kb.block_task(conn, card, reason="which one?", kind="needs_input")
    first = wd.PendingWakes(wd.state_path())
    first.add(board="default", sub={"task_id": card, "platform": "discord", "chat_id": "c1"}, sub_profile=None,
              cursor=10**6, kinds=["blocked"], text="t", reason="gate", owner="owner", home_sid=None, session_key="",
              event_ts=1)
    first.write()
    asked = []
    for target, reads in (("default", []), ("second", [card])):
        link.unlink()
        link.symlink_to(boards.paths[target])
        runner = SimpleNamespace()
        asyncio.run(wd._fire_due(runner, None, lambda row: asked.append(row["task_id"]) or "gate"))
        assert [row["task_id"] for row in runner._kanban_pending_wakes.rows.values()] == [card]
        assert asked == reads


def test_a_wake_that_waited_for_a_slot_works_on_the_board_it_was_claimed_on(boards, monkeypatch):
    """From the claim over the wait to the helper's writes and its handback, each from the claim or its state file."""
    from gateway import kanban_boomerang_wake as bw
    from gateway import kanban_wake_queue as wq
    from gateway.kanban_wake_disposition import AUTO, Disposition

    auto = Disposition(AUTO, "fork", 0, "completed")
    queue = wq.WakeQueue()
    queue.restored = True
    monkeypatch.setattr(wq, "QUEUE", queue)
    monkeypatch.setattr(wq, "read_cap", lambda: 1)
    monkeypatch.setattr(wq, "_CHECK_RETRY_S", 0.0)
    monkeypatch.setattr(wq, "_home_now", lambda *_a: {})
    monkeypatch.setattr(wq, "_owner_gate", lambda *_a: None)
    monkeypatch.setattr(wq, "classify_now", lambda *_a: auto)
    monkeypatch.setattr(bw, "opted_in", lambda _task: True)
    slug, card = _claimed(boards)
    file = boards.paths["second" if boards.pinned else "default"]
    with kb.connect_closing(file, readonly=True) as conn:
        done = next(e.id for e in kb.list_events(conn, card) if e.kind == "completed")
    started = []

    async def helper(_runner, entry, state):
        started.append(entry["event_id"])
        if len(started) == 1:
            await free.wait()
            return
        bw.record_surface(entry, "what it read")
        bw._breadcrumb(entry, {"summary": "a second line"})
        did, row = bw.handback_row(json.loads(json.dumps(entry)), {"action": "surface"}, turn_text="t")
        assert wq.done_parts(row, did) == set()
        state.put_handback(did, {**row, bw.TURN_RECEIPT: True})
        assert bw._settle_receipt(state, did)

    async def go():
        for event_id in (done, done + 1000):
            assert await bw.dispatch(
                SimpleNamespace(), board=slug, task=SimpleNamespace(id=card, title="t"), event_id=event_id,
                kind="completed", event_ts=1, disposition=auto, home_sid=None, route={}, wake_text="t", path="notifier")
        tasks = list(bw._INFLIGHT.values())
        free.set()
        await asyncio.wait_for(asyncio.gather(*tasks), 30)

    free = asyncio.Event()
    monkeypatch.setattr(bw, "run_entry", helper)
    monkeypatch.setattr(wq, "_claimed_event", lambda found, _claim: next(e for e in found.events if e.id == done))
    with boards.visits() as seen:
        asyncio.run(go())
    assert started == [done, done + 1000]
    assert seen == ["second" if boards.pinned else "default"]
    with kb.connect_closing(file, readonly=True) as conn:
        said = [c.body for c in kb.list_comments(conn, card)]
        assert ["what it read" in said[0], "a second line" in said[1], len(said)] == [True, True, 2]
        assert [e.kind for e in kb.list_events(conn, card)].count(bw.DELIVERED_KIND) == 1


def test_the_owner_wake_and_dead_home_sweeps(boards):
    """Both open each board by its file, so they never needed an exemption."""
    from gateway import dead_home_wake, kanban_owner_wake

    assert [(s, boards.name(str(p))) for s, p in dead_home_wake.board_stores()] == list(
        zip(LIVE, ONE * 3 if boards.pinned else LIVE))
    with boards.visits() as seen:
        dead_home_wake.open_cards_for_channel("c1", state_db=boards.home / "state.db")
    assert seen == (ONE if boards.pinned else ["default", "second"])
    with boards.visits() as seen:
        kanban_owner_wake.scan(kanban_owner_wake.WakeState(boards.home / "wake.json"), 0.0, None)
    assert seen == (ONE if boards.pinned else ["default", "second"])
