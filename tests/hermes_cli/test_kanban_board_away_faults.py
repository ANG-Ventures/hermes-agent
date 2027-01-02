"""The board on another computer: one failing board or batch costs only itself, the owner is still woken, and the
gateway is told what its home left out (t_9e6fa370; the faults an independent read found in #2031 and #2035).

Same rig as ``test_kanban_coordinator``: two kanban homes stand in for two computers, and ``ssh`` runs the far command
under the other home in a child process.
"""
from __future__ import annotations

import contextlib
import json
import logging
import socket
import subprocess
import time

import pytest

from hermes_cli import kanban_coordinator as kco
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_notify as kbn

from tests.hermes_cli import test_kanban_coordinator as _rig
from tests.hermes_cli.test_kanban_coordinator import (
    _TICKS, _board_on_b_stale_copy_on_a, _claim_items, _handoff_on_board, _home_goes_quiet, _one_gateway_tick,
    _review_handoff_on_b, _sent_to)
from tests.waiting import wait_until

pytestmark = pytest.mark.platforms("posix")      # the /bin/sh stand-in for ssh
hosts = _rig.hosts                               # the fixture: two kanban homes


def _open_claim(board: str, task: str) -> str:
    with kbc.connect_closing(board=board) as conn:
        return kbn.list_notify_subs(conn, task)[0]["open_claim"]


# -- on the board's home: the answer is built and encoded per board ----------------------------------------------------

def test_a_card_that_cannot_be_read_takes_no_claim_and_its_batch_is_delivered_when_it_can(hosts, monkeypatch):
    """Prism 04f9fa61a5d5 and 3c59058d950e. The claim had moved the cursor when the card was read: the row went out
    without its card, then stayed behind as a claim, and each gateway that took it over counted a try against a
    batch no gateway ever got, until the batch was given up."""
    from gateway import kanban_watchers_notifier as kwn
    _board_on_b_stale_copy_on_a(hosts)
    task = _review_handoff_on_b(hosts)
    # two gateways have died with the batch already: one more try is all it has
    with kbc.connect_closing() as conn:
        last = conn.execute("SELECT MAX(id) FROM task_events WHERE task_id = ?", (task,)).fetchone()[0]
        dead = f"0:{last}:{int(time.time())}:1:{kwn.MAX_CLAIMS - 1}:{kwn._claim_host()}|999999999:1"
        with kb.write_txn(conn):
            conn.execute("UPDATE kanban_notify_subs SET last_event_id = ?, open_claim = ?", (last, dead))
    item = {**_claim_items(("default", task))[0], "how": {"stamp": kwn._stamp(kwn.MAX_CLAIMS), "take_over": dead}}
    with monkeypatch.context() as broken:
        broken.setattr(kb, "get_task", lambda *a, **k: (_ for _ in ()).throw(ValueError("bad row")))
        for _ in range(kwn.MAX_CLAIMS + 1):
            got = kwn.home_claim([item])
            assert got["rows"] == [] and "bad row" in got["left_out"][f"default: card {task}"]
    assert _open_claim("default", task) == dead                 # no try was counted: the claim is as it was
    again = kwn.home_claim([item])
    assert [(row["i"], row["task"]["id"], [ev["kind"] for ev in row["events"]]) for row in again["rows"]] == [
        (0, task, ["review_requested"])] and again["left_out"] == {}


def test_a_value_that_cannot_be_sent_costs_its_subscription_only(hosts, monkeypatch):
    """Prism 465c0cb6f61f. A BLOB in one row made the whole answer fail to encode: every board's part was lost."""
    from gateway import kanban_watchers_notifier as kwn
    _board_on_b_stale_copy_on_a(hosts)
    healthy = _review_handoff_on_b(hosts)
    garbled = _handoff_on_board("garbled")
    with kbc.connect_closing(board="garbled") as conn:
        conn.execute("UPDATE kanban_notify_subs SET user_id = X'FF'")
    monkeypatch.setattr(kwn, "_board_slugs_once", lambda _kb: iter(["garbled", "default"]))
    listed = json.loads(json.dumps(kwn.home_pending(["default"], True)))        # what serve-reader prints
    assert [(item["board"], item["sub"]["task_id"]) for item in listed["items"]] == [("default", healthy)]
    assert list(listed["left_out"]) == [f"garbled: card {garbled}"]


def test_a_first_open_keeps_to_the_short_wait_too(hosts, monkeypatch):
    """Prism 0cf7fc4fba4d. The wait was set on the open connection: a board whose first open in the process has to
    initialise waited the configured time (and the 10 s init retry) before that. 13.2 s measured for one board."""
    from gateway import kanban_watchers_notifier as kwn
    _board_on_b_stale_copy_on_a(hosts)
    _review_handoff_on_b(hosts)
    monkeypatch.setenv("HERMES_KANBAN_BUSY_TIMEOUT_MS", "8000")
    monkeypatch.setattr(kwn, "_HOME_LOCK_WAIT_MS", 50)
    monkeypatch.setattr(kwn, "_board_slugs_once", lambda _kb: iter(["default"]))
    with contextlib.closing(kbc.connect(board="default")) as writer:
        writer.execute("BEGIN IMMEDIATE")
        kbc._INITIALIZED_PATHS.clear()
        token = kbc._FORCE_INITIALIZATION.set(True)
        began = time.monotonic()
        try:
            listed = kwn.home_pending(["default"], True)
        finally:
            kbc._FORCE_INITIALIZATION.reset(token)
        took = time.monotonic() - began
        writer.execute("ROLLBACK")
    assert listed["items"] == [] and list(listed["left_out"]) == ["default"]
    assert took < 4.0, took                                     # not the 8 s the board is configured for


def test_boards_locked_at_once_share_one_wait_and_the_others_are_still_answered(hosts, monkeypatch):
    """Four held boards waited 30 s each, one after the other: the asker's 120 s ran out and no board was answered."""
    from gateway import kanban_watchers_notifier as kwn
    assert kwn._HOME_CALL_S < kco.NOTIFY_S
    monkeypatch.setattr(kwn, "_HOME_CALL_S", 3.0)
    _board_on_b_stale_copy_on_a(hosts)
    healthy = _review_handoff_on_b(hosts)
    held = {f"held{n}": _handoff_on_board(f"held{n}") for n in range(4)}
    with contextlib.ExitStack() as writers:
        for board in held:
            writers.enter_context(contextlib.closing(kbc.connect(board=board))).execute("BEGIN IMMEDIATE")
        began = time.monotonic()
        got = kwn.home_claim(_claim_items(*held.items(), ("default", healthy)))
        took = time.monotonic() - began
    assert [row["i"] for row in got["rows"]] == [4] and sorted(got["left_out"]) == sorted(held)
    assert took < 3.0 + 3.0, took
    later = kwn.home_claim(_claim_items(*held.items()))
    assert [row["i"] for row in later["rows"]] == [0, 1, 2, 3]  # the writers are done: nothing was lost


# -- on the gateway: one batch, one board, one row ---------------------------------------------------------------------

def _dead_claim_nobody_can_end(board: str, task: str) -> None:
    """The subscription's batch ended three gateways (``MAX_CLAIMS``) and its card row is gone: the give-up's comment
    is refused by the board, every time."""
    from gateway.kanban_watchers_notifier import MAX_CLAIMS, _claim_host
    with kbc.connect_closing(board=board) as conn:
        last = conn.execute("SELECT MAX(id) FROM task_events WHERE task_id = ?", (task,)).fetchone()[0]
        with kb.write_txn(conn):
            conn.execute("UPDATE kanban_notify_subs SET last_event_id = ?, open_claim = ? WHERE task_id = ?",
                         (last, f"0:{last}:{int(time.time())}:1:{MAX_CLAIMS}:{_claim_host()}|999999999:1", task))
            conn.execute("DELETE FROM tasks WHERE id = ?", (task,))


@_TICKS
def test_a_batch_its_board_will_not_end_costs_no_other_board_its_notices(hosts, monkeypatch):
    from gateway import shutdown_forensics
    monkeypatch.setattr(shutdown_forensics, "start_page", lambda *a, **k: True)
    _board_on_b_stale_copy_on_a(hosts)
    _dead_claim_nobody_can_end("sick", _handoff_on_board("sick"))
    healthy = _review_handoff_on_b(hosts)
    hosts("a")
    chat = _one_gateway_tick(monkeypatch)
    assert _sent_to(chat) == ["c1"] and healthy in chat.sent[0][1]
    assert chat.runner._kanban_home_link.misses == 0             # the home answers: this is no silence


@_TICKS
def test_a_board_the_home_leaves_out_is_reported_paged_and_named_when_it_is_back(hosts, monkeypatch, caplog):
    from gateway import kanban_home_link as khl
    _board_on_b_stale_copy_on_a(hosts)
    sick = _handoff_on_board("sick")
    with kbc.connect_closing(board="sick") as conn:
        conn.execute("UPDATE kanban_notify_subs SET last_event_id = 'not a number'")
    healthy = _review_handoff_on_b(hosts)
    hosts("a")
    pages: list = []
    monkeypatch.setattr(khl, "_page", lambda *page: pages.append(page))
    monkeypatch.setattr(khl, "MISSES_FAULT", 2)

    def said(level: int) -> list:
        return [r.getMessage() for r in caplog.records if "board sick" in r.getMessage() and r.levelno >= level]
    with caplog.at_level(logging.DEBUG, logger="gateway.run"):
        chat = _one_gateway_tick(monkeypatch)
        assert _sent_to(chat) == ["c1"] and healthy in chat.sent[0][1]      # the other board is delivered
        assert said(logging.WARNING) == [] and pages == []                  # once is a blip
        monkeypatch.setattr(khl, "SILENT_PAGE_S", 0.0)
        chat = _one_gateway_tick(monkeypatch, chat.runner)
        assert len(said(logging.ERROR)) == 1 and "out of 2 answers in a row" in said(logging.ERROR)[0]
        wait_until(lambda: pages, what="the page for the board left out")
        assert [(page[0], page[3]) for page in pages] == [("b-host", f"sick: card {sick}")]
        assert chat.runner._kanban_home_link.misses == 0
        hosts("b")
        with kbc.connect_closing(board="sick") as conn:
            conn.execute("UPDATE kanban_notify_subs SET last_event_id = 0")
        hosts("a")
        chat = _one_gateway_tick(monkeypatch, chat.runner)
    assert _sent_to(chat) == ["c1"] and sick in chat.sent[0][1]             # nothing was lost while it was out
    assert "is in the home's answer again" in said(logging.WARNING)[-1] and len(pages) == 1


def _home_on_another_commit(monkeypatch, change) -> None:
    """The home's answer to ``notify-claim`` as another commit would send it: ``change(row)`` edits each row."""
    send = kco._send

    def other(pointer, serve, payload, **kw):
        done = send(pointer, serve, payload, **kw)
        if serve != "serve-reader" or payload["reader"] != "notify-claim" or done.returncode:
            return done
        *before, last = done.stdout.strip().splitlines()
        answer = json.loads(last)
        for row in answer["rows"]:
            change(row)
        return subprocess.CompletedProcess(done.args, 0, "\n".join([*before, json.dumps(answer)]), done.stderr)
    monkeypatch.setattr(kco, "_send", other)


@_TICKS
def test_a_home_on_a_newer_commit_is_still_delivered_and_a_row_that_cannot_be_read_is_reported(hosts, monkeypatch):
    _board_on_b_stale_copy_on_a(hosts)
    task = _review_handoff_on_b(hosts)
    hosts("a")
    with monkeypatch.context() as line:         # an older home: a field every card has is missing
        _home_on_another_commit(line, lambda row: row["task"].pop("id"))
        chat = _one_gateway_tick(line)
    assert (chat.sent, chat.woken) == ([], [])
    assert list(chat.runner._kanban_home_link.boards) == ["default"]        # said, and paged like a silent home
    with monkeypatch.context() as line:         # a newer home: fields this commit does not know
        _home_on_another_commit(line, lambda row: [d.update(column_of_a_newer_commit=1)
                                                   for d in (row["task"], *row["events"])])
        chat = _one_gateway_tick(line, chat.runner)
    assert _sent_to(chat) == ["c1"] and task in chat.sent[0][1] and len(chat.woken) == 1
    assert chat.runner._kanban_home_link.boards == {}


@_TICKS
def test_a_home_that_hangs_after_the_claim_is_waited_for_once_in_the_tick(hosts, monkeypatch):
    _board_on_b_stale_copy_on_a(hosts)
    tasks = [_review_handoff_on_b(hosts, f"card {n}") for n in range(3)]
    hosts("a")
    waited: list = []
    with monkeypatch.context() as line:
        _home_goes_quiet(line, lambda reader, _kw: reader in ("notify-facts", "notify-sub-op", "notify-owner-scan")
                         and not waited.append(reader), hangs=True)
        chat = _one_gateway_tick(line)
    assert _sent_to(chat) == ["c1"] * 3 and all(any(task in text for _to, text in chat.sent) for task in tasks)
    # each wait is 120 s on a real line: the facts, one cursor write; the other two writes and the owner-wake scan
    # are not sent
    assert waited == ["notify-facts", "notify-sub-op"]
    again = _one_gateway_tick(monkeypatch, chat.runner)
    assert (again.sent, again.woken) == ([], [])                            # settled when the home answered again


def test_a_move_under_way_is_not_a_silent_home_until_it_takes_too_long(hosts, monkeypatch):
    from gateway import kanban_home_link as khl
    a = hosts("a")
    kco.write_pointer(a, kco.Pointer(kco.MOVING, "b-host", "", "", 0))
    pages: list = []
    monkeypatch.setattr(khl, "_page", lambda *page: pages.append(page))
    monkeypatch.setattr(khl, "SILENT_PAGE_S", 0.0)
    chat = None
    for _ in range(khl.MISSES_FAULT + 1):
        chat = _one_gateway_tick(monkeypatch, chat and chat.runner)
    link = chat.runner._kanban_home_link
    assert link.misses == 0 and pages == []
    monkeypatch.setattr(khl, "MOVING_PAGE_S", 0.0)
    for _ in range(2):
        chat = _one_gateway_tick(monkeypatch, chat.runner)
    wait_until(lambda: pages, what="the page for the move that does not end")
    assert [(page[0], page[4]) for page in pages] == [("b-host", True)]    # once


def test_a_move_ends_the_silences_counted_before_it(monkeypatch):
    """Prism 10a76305b803. A board left out once, a six-minute move, the board left out again: paged at once, as if
    the move had been six minutes of silence."""
    from types import SimpleNamespace
    from gateway import kanban_home_link as khl
    clock, pages = [0.0], []
    monkeypatch.setattr(khl, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(khl, "_start_page", lambda *page: pages.append(page))
    link, there = khl.HomeLink(), kco.Pointer(kco.AWAY, "b-host", "b", "", 1)
    link.answered(there, {"sick": "will not open"})
    clock[0] = khl.SILENT_PAGE_S + 60
    link.moving(kco.Pointer(kco.MOVING, "b-host", "", "", 1))
    link.answered(there, {"sick": "will not open"})
    assert pages == []
    clock[0] += khl.SILENT_PAGE_S
    link.answered(there, {"sick": "will not open"})
    assert [(page[0], page[3]) for page in pages] == [("b-host", "sick")]


def _second_event_on(board: str, task: str) -> None:
    with kbc.connect_closing(board=board) as conn:
        assert kb.complete_task(conn, task, summary="finished on b")


@_TICKS
def test_a_settlement_the_home_does_not_take_stops_no_other_boards_write(hosts, monkeypatch):
    """Prism fc1a9d2b5424. The cursor write of one board ran into the time limit; the write of the next board was
    not sent, in that tick and in every tick after it: its claim stayed open and its news were never claimed."""
    _board_on_b_stale_copy_on_a(hosts)
    hangs = _review_handoff_on_b(hosts)                           # board default: listed first
    other = _handoff_on_board("other")
    hosts("a")
    send, asked, other_line_down = kco._send, [], [True]

    def line(pointer, serve, payload, **kw):
        if serve == "serve-reader" and payload["reader"] == "notify-sub-op":
            board = payload["kwargs"]["board"]
            asked.append(board)
            if board == "default":      # the home never begins this write; the asker waits its whole time limit
                raise subprocess.TimeoutExpired(["ssh"], kw.get("timeout", kco.CALL_S))
            if other_line_down[0]:      # not sent at all
                raise OSError("no process slot")
        return send(pointer, serve, payload, **kw)
    monkeypatch.setattr(kco, "_send", line)

    chat = _one_gateway_tick(monkeypatch)
    assert len(chat.sent) == 2 and asked == ["default", "other"]  # delivered; the second write was still tried
    del asked[:]
    chat = _one_gateway_tick(monkeypatch, chat.runner)
    assert asked == ["default", "other"]
    hosts("b")
    _second_event_on("other", other)
    hosts("a")
    del asked[:]
    other_line_down[0] = False
    chat = _one_gateway_tick(monkeypatch, chat.runner)
    assert asked[:2] == ["other", "default"]                      # the one that ran into the limit goes last
    assert [other in text for _to, text in chat.sent] == [True] and hangs not in chat.sent[0][1]
    hosts("b")
    assert _open_claim("default", hangs)                          # still owed to the board, and not delivered twice


# -- the owner's wake --------------------------------------------------------------------------------------------------

def _gateway_with_an_owner_session(monkeypatch, tmp_path):
    """A gateway on this computer and the session id of a chat it holds: ``(runner, session id)``."""
    from gateway import kanban_home_route as hr
    from gateway.config import GatewayConfig, Platform
    from gateway.run import GatewayRunner
    from gateway.session import SessionSource, SessionStore
    from hermes_state import SessionDB
    store = SessionStore(sessions_dir=tmp_path / "sessions", config=GatewayConfig())
    store._db = SessionDB(db_path=tmp_path / "state.db")
    owner = store.get_or_create_session(SessionSource(platform=Platform.DISCORD, chat_id="c1", chat_type="group",
                                                      user_id="u1"))
    monkeypatch.setattr(hr, "read_session_row", lambda sid: None)
    runner = GatewayRunner.__new__(GatewayRunner)
    runner._kanban_dispatcher_lock_handle = object()
    runner.session_store = store
    runner._active_profile_name = lambda: "default"
    return runner, owner.session_id


def _blocked_for_input(session_id: str, board: str = "default", title: str = "needs the owner") -> str:
    """A card made and blocked on this computer, nobody subscribed."""
    with kbc.connect_closing(board=board) as conn:
        task = kb.create_task(conn, title=title, assignee="alpha", session_id=session_id)
        kb.claim_task(conn, task)
        assert kb.block_task(conn, task, reason="which one of the two?", kind="needs_input")
    return task


@_TICKS
def test_a_block_for_input_on_the_boards_home_wakes_the_cards_owner_without_a_subscription(hosts, monkeypatch, tmp_path):
    """The owner-wake scan read the copy the board left behind: a card made on the new home, and every event after
    the move, woke nobody unless a chat was subscribed."""
    _board_on_b_stale_copy_on_a(hosts)
    hosts("a")
    runner, owner = _gateway_with_an_owner_session(monkeypatch, tmp_path)
    hosts("b")
    task = _blocked_for_input(owner)            # after the board left a
    hosts("a")
    chat = _one_gateway_tick(monkeypatch, runner)
    assert chat.sent == [] and len(chat.woken) == 1
    assert task in chat.woken[0] and "which one of the two?" in chat.woken[0]
    again = _one_gateway_tick(monkeypatch, runner)
    assert again.woken == []                                               # once


@_TICKS
def test_a_card_the_scan_cannot_send_costs_its_row_only_and_the_gateway_is_told(hosts, monkeypatch, tmp_path):
    """Prism 0cf05adca0ec. A BLOB in one card's title made the whole scan answer fail to encode: no owner on any
    board was woken, at every tick."""
    from gateway import kanban_home_link as khl
    _board_on_b_stale_copy_on_a(hosts)
    hosts("a")
    runner, owner = _gateway_with_an_owner_session(monkeypatch, tmp_path)
    hosts("b")
    kb.create_board("garbled", name="garbled")
    bad = _blocked_for_input(owner, "garbled")
    with kbc.connect_closing(board="garbled") as conn:
        conn.execute("UPDATE tasks SET title = X'7469746C65' WHERE id = ?", (bad,))
    task = _blocked_for_input(owner)
    hosts("a")
    pages: list = []
    monkeypatch.setattr(khl, "_page", lambda *page: pages.append(page))
    monkeypatch.setattr(khl, "SILENT_PAGE_S", 0.0)
    chat = _one_gateway_tick(monkeypatch, runner)
    assert len(chat.woken) == 1 and task in chat.woken[0]
    link = runner._kanban_home_link
    row, = link.scans
    assert row.startswith("garbled: event ") and link.boards == {} and link.misses == 0
    wait_until(lambda: pages, what="the page for the row the scan leaves out")
    assert [(page[0], page[3], page[5]) for page in pages] == [("b-host", row, True)]
    hosts("b")
    with kbc.connect_closing(board="garbled") as conn:
        conn.execute("UPDATE tasks SET title = 'readable again' WHERE id = ?", (bad,))
    hosts("a")
    chat = _one_gateway_tick(monkeypatch, runner)
    assert len(chat.woken) == 1 and bad in chat.woken[0]                    # the row was read again
    assert link.scans == {}


@_TICKS
def test_a_scan_the_home_does_not_answer_is_counted_though_the_notifier_is_answered(hosts, monkeypatch, tmp_path):
    """Prism 82891b365979. The scan's timeout was a debug line, and the notifier's answered calls kept the home
    counted as healthy: owners were not woken and nothing said so."""
    from gateway import kanban_home_link as khl
    _board_on_b_stale_copy_on_a(hosts)
    hosts("a")
    runner, owner = _gateway_with_an_owner_session(monkeypatch, tmp_path)
    hosts("b")
    task = _blocked_for_input(owner)
    hosts("a")
    pages: list = []
    monkeypatch.setattr(khl, "_page", lambda *page: pages.append(page))
    monkeypatch.setattr(khl, "SILENT_PAGE_S", 0.0)
    with monkeypatch.context() as line:
        _home_goes_quiet(line, lambda reader, _kw: reader == "notify-owner-scan", hangs=True, late=[])
        chat = _one_gateway_tick(line, runner)
    assert chat.woken == [] and runner._kanban_home_link.misses == 0
    wait_until(lambda: pages, what="the page for the scan that is not answered")
    assert [(page[0], page[3], page[5]) for page in pages] == [("b-host", "", True)]
    chat = _one_gateway_tick(monkeypatch, runner)
    assert len(chat.woken) == 1 and task in chat.woken[0] and runner._kanban_home_link.scans == {}


# -- which computer is the board's first home --------------------------------------------------------------------------

def test_the_first_home_knows_itself_under_another_spelling_of_its_name(tmp_path, monkeypatch):
    kco.write_pointer(tmp_path, kco.Pointer(kco.HERE, "Mac-Studio.local", epoch=2, origin="Mac-Studio.local"))
    monkeypatch.setattr(socket, "gethostname", lambda: "ci-box.lan")        # another computer is a guest
    assert "not Mac-Studio.local" in kco.guest_home(tmp_path)
    (tmp_path / "fleet").mkdir()
    (tmp_path / "fleet" / "ci-hosts.json").write_text(json.dumps(
        {"hosts": {"studio": {"transport": "local", "ssh_alias": "mac-studio", "host_label": "ci-box.lan"}}}))
    monkeypatch.setattr(socket, "gethostname", lambda: "Mac-Studio.lan")    # the network it is on changed
    assert "not Mac-Studio.local" in kco.guest_home(tmp_path)   # no first label is compared (Prism a20cb80c8a63):
    (tmp_path / "config").mkdir()                               # known again once the registry lists both names
    (tmp_path / "config" / "fleet-hosts.json").write_text(json.dumps(
        {"hosts": {"mac-studio": {"aliases": ["Mac-Studio.local", "Mac-Studio.lan"]}}}))
    assert kco.guest_home(tmp_path) == ""
    # known to the fleet's registry by an alias only
    monkeypatch.setattr(socket, "gethostname", lambda: "ci-box.lan")
    (tmp_path / "fleet" / "ci-hosts.json").write_text(json.dumps(
        {"hosts": {"studio": {"transport": "local", "ssh_alias": "the-studio", "host_label": "ci-box.lan"}}}))
    kco.write_pointer(tmp_path, kco.Pointer(kco.HERE, "the-studio", epoch=2, origin="the-studio"))
    assert kco.guest_home(tmp_path) == ""
    assert not kco.same_host("ace-ai", "the-studio", tmp_path)


def test_two_registered_computers_that_share_a_first_label_are_never_one(tmp_path, monkeypatch):
    """Prism 6512783a7606. The name without its domain was compared whatever the registry said: after a move between
    ``node.prod.example`` and ``node.stage.example`` the new home took itself for the board's first one, and started
    the cards that name the first one's files."""
    (tmp_path / "fleet").mkdir()
    (tmp_path / "fleet" / "fleet-roles.json").write_text(json.dumps(
        {"hosts": {"pool-prod": {"roles": {"kanban-worker": {}}}, "pool-stage": {"roles": {"kanban-worker": {}}}}}))
    (tmp_path / "fleet" / "ci-hosts.json").write_text(json.dumps({"hosts": {
        "pool-prod": {"host_label": "node.prod.example"}, "pool-stage": {"host_label": "node.stage.example"}}}))
    kco.write_pointer(tmp_path, kco.Pointer(kco.HERE, "node.stage.example", epoch=2, origin="node.prod.example"))
    monkeypatch.setattr(socket, "gethostname", lambda: "node.stage.example")
    assert "not node.prod.example" in kco.guest_home(tmp_path)
    monkeypatch.setattr(socket, "gethostname", lambda: "node.lan")          # one of the two; which is not known
    assert "not node.prod.example" in kco.guest_home(tmp_path)
    monkeypatch.setattr(socket, "gethostname", lambda: "pool-prod")         # the first home under its registry id
    assert kco.guest_home(tmp_path) == ""


def test_the_rows_one_board_leaves_out_are_one_page_and_another_board_is_its_own(monkeypatch):
    """t_1c7cdcee F5/F6. A row left out is paged once; many rows of one board at once (a table gone bad) must not
    be as many pages."""
    from types import SimpleNamespace
    from gateway import kanban_home_link as khl
    clock, pages = [0.0], []
    monkeypatch.setattr(khl, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(khl, "_start_page", lambda *page: pages.append(page))
    link, there = khl.HomeLink(), kco.Pointer(kco.AWAY, "b-host", "b", "", 1)
    out = {"default: event 4": "bad", "default: event 9": "bad", "other: event 2": "bad", "third": "will not open"}
    link.scanned(there, out)
    clock[0] = khl.SILENT_PAGE_S + 60
    link.scanned(there, out)
    link.scanned(there, out)
    assert [page[3] for page in pages] == ["default: event 4", "other: event 2", "third"]
    assert "1 more row(s)" in pages[0][2] and "more row" not in pages[1][2]
    text = khl._message(*pages[0])
    assert "event 4 on board `default`" in text and "It alone is skipped" in text


@pytest.mark.parametrize("registry", [{}, {"pool-prod": "node.prod.example"}, {"pool-stage": "node.stage.example"}],
                         ids=["neither registered", "only the first home", "only the new home"])
def test_a_name_the_registry_does_not_know_is_no_other_computer(tmp_path, monkeypatch, registry):
    """t_1c7cdcee F1. The name without its domain decided unless BOTH computers were registered, and an unregistered
    one was even given the other's registry id through it: the new home started the cards meant for the first."""
    (tmp_path / "fleet").mkdir()
    (tmp_path / "fleet" / "fleet-roles.json").write_text(json.dumps(
        {"hosts": {host: {"roles": {"kanban-worker": {}}} for host in registry}}))
    (tmp_path / "fleet" / "ci-hosts.json").write_text(json.dumps(
        {"hosts": {host: {"host_label": label} for host, label in registry.items()}}))
    kco.write_pointer(tmp_path, kco.Pointer(kco.HERE, "node.stage.example", epoch=2, origin="node.prod.example"))
    monkeypatch.setattr(socket, "gethostname", lambda: "node.stage.example")
    assert "not node.prod.example" in kco.guest_home(tmp_path)
    assert kco.own_pool_host(tmp_path) == ("pool-stage" if "pool-stage" in registry else "")
    assert kco.same_host("node.stage.example", "NODE.stage.example", tmp_path)      # its exact self
    # Prism a20cb80c8a63: a guest that calls itself by the first label of a registered name is not that computer
    monkeypatch.setattr(socket, "gethostname", lambda: "node")
    assert "not node.prod.example" in kco.guest_home(tmp_path) and kco.own_pool_host(tmp_path) == ""
    assert not kco.same_host("Mac-Studio.local", "Mac-Studio.lan", tmp_path)        # unregistered: a guest, cards wait


# -- the card as the claim found it ------------------------------------------------------------------------------------

@pytest.mark.parametrize("when", ["reopened before the claim", "ended after the claim"])
def test_the_card_a_claim_answers_with_is_the_card_as_the_claim_found_it(hosts, monkeypatch, when):
    """t_1c7cdcee F2. The card was read, then the claim waited for the writer that reopened it: the gateway got a
    finished card with the claim, delivered, and removed the subscription of a card that was live again. The read
    stays before the commit, so a card ended right after the claim is still told (the race the old order had)."""
    from gateway import kanban_watchers_notifier as kwn
    _board_on_b_stale_copy_on_a(hosts)
    task = _review_handoff_on_b(hosts)
    if when.startswith("reopened"):
        with kbc.connect_closing() as conn:
            assert kb.complete_task(conn, task, summary="first completion")
    real = kbn.claim_unseen_events_for_sub

    def writer() -> None:
        with kbc.connect_closing() as conn:
            if when.startswith("reopened"):
                assert kb.reopen_task(conn, task, actor="op", reason="not done")[0]
            else:
                assert kb.complete_task(conn, task, summary="first completion")

    def claim(conn, **kwargs):
        if when.startswith("reopened"):
            writer()                # the writer the claim waited for
        out = real(conn, **kwargs)
        if when.startswith("ended"):
            writer()
        return out
    monkeypatch.setattr(kbn, "claim_unseen_events_for_sub", claim)
    row, = kwn.home_claim([{**_claim_items(("default", task))[0], "how": {"stamp": kwn._stamp()}}])["rows"]
    assert row["task"]["status"] not in kb.NOTIFY_SUB_FINAL_STATUSES


def test_an_event_that_cannot_be_sent_takes_no_claim(hosts):
    """t_1c7cdcee F7, the part that falls out of F2: the events are encoded in the claim's transaction too, so a
    batch no gateway can get counts no try and is never given up."""
    from gateway import kanban_watchers_notifier as kwn
    _board_on_b_stale_copy_on_a(hosts)
    task = _review_handoff_on_b(hosts)
    with kbc.connect_closing() as conn:
        conn.execute("UPDATE task_events SET actor_profile = X'FF' WHERE task_id = ? AND kind = 'review_requested'", (task,))
    got = kwn.home_claim([{**_claim_items(("default", task))[0], "how": {"stamp": kwn._stamp()}}])
    assert got["rows"] == [] and list(got["left_out"]) == [f"default: card {task}"]
    assert _open_claim("default", task) is None


# -- one bad row costs that row ----------------------------------------------------------------------------------------

@_TICKS
def test_an_event_row_that_cannot_be_read_stops_no_other_card_of_its_board(hosts, monkeypatch):
    """t_1c7cdcee F6. One event with an unreadable ``run_id`` left its whole board out of the notifier's answer:
    the healthy cards of the board, which is most cards, were told nothing."""
    _board_on_b_stale_copy_on_a(hosts)
    bad, good = _review_handoff_on_b(hosts, "bad row"), _review_handoff_on_b(hosts, "healthy")
    with kbc.connect_closing() as conn:
        conn.execute("UPDATE task_events SET run_id = X'FF' WHERE task_id = ? AND kind = 'review_requested'", (bad,))
    hosts("a")
    chat = _one_gateway_tick(monkeypatch)
    assert len(chat.sent) == 1 and good in chat.sent[0][1]
    assert list(chat.runner._kanban_home_link.boards) == [f"default: card {bad}"]


def _scan_state(**more) -> dict:
    """What a gateway of this version sends to the scan on the board's home, with nothing held yet."""
    from gateway import kanban_owner_wake_away as owa
    return {**{name: {} for name in owa._SCAN_STATE}, "record": owa.RECORD, **more}


def _sent_again(answer: dict, **more) -> dict:
    """The home's answer as the gateway sends it with its next scan."""
    from gateway import kanban_owner_wake_away as owa
    return {**{name: answer[name] for name in owa._SCAN_STATE}, "record": owa.RECORD, **more}


def _held_cards(answer: dict) -> set:
    return {card["task_id"] for card in answer["pending"].values()}


def test_a_title_that_is_not_utf8_costs_its_row_and_is_named_and_read_again(hosts, monkeypatch, tmp_path):
    """t_1c7cdcee F5. The scan caught the decode error itself: no owner on the board was woken, and the answer named
    nothing, so the gateway logged and paged nothing."""
    from gateway import kanban_owner_wake as ow
    _board_on_b_stale_copy_on_a(hosts)
    hosts("b")
    bad, good = _blocked_for_input("s1", title="bad"), _blocked_for_input("s1", title="good")
    with kbc.connect_closing() as conn:
        conn.execute("UPDATE tasks SET title = CAST(X'FF41' AS TEXT) WHERE id = ?", (bad,))
    one = json.loads(json.dumps(ow.home_scan(_scan_state(), time.time())))
    row, = one["left_out"]
    assert _held_cards(one) == {good} and row.startswith("default: event ") and "decode" in one["left_out"][row]
    assert one["row_failures"] == {row.replace(": event ", "|"): 1}                 # counted
    with kbc.connect_closing() as conn:
        conn.execute("UPDATE tasks SET title = 'readable again' WHERE id = ?", (bad,))
    # repaired after the first scan's 10-minute look back (Prism 5f20c0f6c4dc): the row is owed, not looked for again
    two = ow.home_scan(_sent_again(one), time.time() + 601)
    assert _held_cards(two) == {good, bad} and two["left_out"] == {} and two["row_failures"] == {}


def test_a_scan_that_runs_out_of_time_answers_with_the_cursors_it_reached(hosts, monkeypatch):
    """t_1c7cdcee F4. The scan answered only when every board was read, GitHub reads included; a scan the asker
    stopped waiting for moved no cursor, so the next one began again, for good, and no board's owner was woken."""
    from gateway import kanban_owner_wake as ow
    _board_on_b_stale_copy_on_a(hosts)
    hosts("b")
    reads: list = []

    def health(repo, number):
        reads.append(number)
        time.sleep(0.2)  # health: allow HX013 -- the slow GitHub read is the behaviour under test
        return {"state": "open", "mergeable_state": "clean", "failing": [], "labels": [], "head": "h"}
    monkeypatch.setattr(ow, "default_pr_health", lambda: health)
    with kbc.connect_closing() as conn:
        for n in range(6):
            card = kb.create_task(conn, title=f"c{n}", assignee="alpha", session_id="s1")
            kb.claim_task(conn, card)
            kb.request_review(conn, card, summary=f"https://github.com/ANG-Ventures/hermes-agent/pull/{n + 1}",
                              expected_run_id=kb.get_task(conn, card).current_run_id)
    kb.create_board("other", name="other")
    elsewhere = _blocked_for_input("s1", "other")
    state, answers = _scan_state(), []
    for _ in range(8):
        began = time.monotonic()
        state = ow.home_scan(_sent_again(state, within=0.6), time.time())
        assert time.monotonic() - began < 1.5                   # it stops; the asker (NOTIFY_S) is answered
        answers.append(dict(state["cursors"]))
        if len(reads) == 6:
            break
    assert len(answers) > 1 and answers[0]["default"] < answers[-1]["default"]      # it went on, not back
    assert sorted(reads) == [1, 2, 3, 4, 5, 6]                                      # each PR read once
    assert elsewhere in _held_cards(state) and "other" in answers[0]                # the other board had its part


def test_a_pr_github_does_not_answer_for_holds_up_no_other_card_and_is_named_when_it_stays_unknown(hosts, monkeypatch):
    """t_1c7cdcee F5's rule for a row that is not bad, only not known yet: the scan goes past it and reads it again.
    It is not named, so a GitHub outage is not one page per handback, until it has stayed unknown for ten scans."""
    from gateway import kanban_owner_wake as ow
    _board_on_b_stale_copy_on_a(hosts)
    hosts("b")
    monkeypatch.setattr(ow, "default_pr_health", lambda: lambda repo, number: None)
    with kbc.connect_closing() as conn:
        handback = kb.create_task(conn, title="handback", assignee="alpha", session_id="s1")
        kb.claim_task(conn, handback)
        kb.request_review(conn, handback, summary="https://github.com/ANG-Ventures/hermes-agent/pull/7",
                          expected_run_id=kb.get_task(conn, handback).current_run_id)
    behind = _blocked_for_input("s1")
    state = ow.home_scan(_scan_state(), time.time())
    assert _held_cards(state) == {behind} and state["left_out"] == {} and list(state["row_failures"].values()) == [1]
    for _ in range(ow.ROW_RETRY_LIMIT - 1):
        state = ow.home_scan(_sent_again(state), time.time())
    row, = state["left_out"]
    assert row.startswith("default: event ") and "PrHealthUnknown" in state["left_out"][row]


def test_a_board_not_readable_when_first_seen_keeps_what_it_got_until_it_is_read(hosts, monkeypatch):
    """t_1c7cdcee F8. The first cursor looked back 10 minutes from the first scan that could read the board: a
    board whose repair took longer lost the wakes of the time it could not be read."""
    from gateway import kanban_owner_wake as ow
    _board_on_b_stale_copy_on_a(hosts)
    hosts("b")
    kb.create_board("fresh", name="fresh")
    card = _blocked_for_input("s1", "fresh")
    began = time.time()
    real = kb.connect_readonly
    with monkeypatch.context() as broken:
        broken.setattr(kb, "connect_readonly", lambda db_path=None, **kw: (_ for _ in ()).throw(
            OSError("cannot open")) if "fresh" in str(db_path) else real(db_path=db_path, **kw))
        one = json.loads(json.dumps(ow.home_scan(_scan_state(), began)))
    two = ow.home_scan(_sent_again(one), began + 12 * 60)
    assert card in _held_cards(two)
    assert "fresh" in one["left_out"] and one["unread"] == {"fresh": began} and two["unread"] == {}


# -- held wakes --------------------------------------------------------------------------------------------------------

@_TICKS
@pytest.mark.parametrize("silence", ["the home is silent", "the board is moving"])
def test_a_held_owner_wake_is_kept_through_a_long_silence_and_the_page_says_what_is_held(
        hosts, monkeypatch, tmp_path, silence):
    """t_1c7cdcee F3. A second question on a card waits for the 10-minute window; with the home silent or the board
    moving for over an hour no tick tried the wake, and the first answered tick dropped it as too old, while the
    page for that silence said nothing was lost."""
    import asyncio
    from gateway import kanban_home_link as khl
    from gateway import kanban_owner_wake as ow
    from gateway.config import Platform
    a, _b = _board_on_b_stale_copy_on_a(hosts)
    hosts("a")
    runner, owner = _gateway_with_an_owner_session(monkeypatch, tmp_path)
    pages: list = []
    monkeypatch.setattr(khl, "_start_page", lambda *page: pages.append(page))
    monkeypatch.setattr(khl, "SILENT_PAGE_S", 0.0)

    def tick(now: float) -> list:
        chat = _rig._Chat()
        runner.adapters, runner._running = {Platform.DISCORD: chat}, True
        asyncio.run(ow.tick(runner, now=now))
        return chat.woken
    hosts("b")
    task = _blocked_for_input(owner)
    hosts("a")
    began = time.time()
    assert len(tick(began)) == 1
    hosts("b")
    with kbc.connect_closing() as conn:
        kb.unblock_task(conn, task)
        kb.claim_task(conn, task)
        assert kb.block_task(conn, task, reason="SECOND question", kind="needs_input")
    hosts("a")
    assert tick(began + 60) == []                               # held by the window
    there = kco.read_pointer(a)
    with monkeypatch.context() as line:
        if silence.startswith("the home"):
            _home_goes_quiet(line, lambda reader, _kw: reader == "notify-owner-scan")
        else:
            kco.write_pointer(a, kco.Pointer(kco.MOVING, "b-host", "", "", 1))
        assert tick(began + 120) == []
    kco.write_pointer(a, there)
    woken = tick(began + 65 * 60)
    assert len(woken) == 1 and "SECOND question" in woken[0]
    held = runner._kanban_home_link.held
    assert held.startswith("1 owner wake event(s) of 1 card(s)") and task in held
    if silence.startswith("the home"):
        assert [page[6] for page in pages] == [held]
        assert "Held here until then: 1 owner wake event(s)" in khl._message(*pages[0])


# -- what the cursor's position depends on is saved with it, and read by the scan here and the scan on the home --------

def _owner_tick(runner, now: float, state) -> list:
    """One owner-wake tick of the gateway on this computer with ``state``: the turns it woke."""
    import asyncio
    from gateway import kanban_owner_wake as ow
    from gateway.config import Platform
    chat = _rig._Chat()
    runner.adapters, runner._running = {Platform.DISCORD: chat}, True
    asyncio.run(ow.tick(runner, now=now, state=state))
    return chat.woken


@_TICKS
def test_a_wake_held_while_the_board_was_away_is_still_owed_when_the_board_is_back(hosts, monkeypatch, tmp_path):
    """Prism 688da66b8fb2. The age limit was off only in a tick that found the board away: the first tick after
    the board came back dropped every wake held longer than an hour, with its cursor already past it."""
    from gateway import kanban_owner_wake as ow
    _board_on_b_stale_copy_on_a(hosts)
    hosts("a")
    runner, owner = _gateway_with_an_owner_session(monkeypatch, tmp_path)
    state = ow.WakeState(tmp_path / "wake.json")
    hosts("b")
    task = _blocked_for_input(owner)
    hosts("a")
    began = time.time()
    assert len(_owner_tick(runner, began, state)) == 1
    hosts("b")
    with kbc.connect_closing() as conn:
        kb.unblock_task(conn, task)
        kb.claim_task(conn, task)
        assert kb.block_task(conn, task, reason="SECOND question", kind="needs_input")
    hosts("a")
    assert _owner_tick(runner, began + 60, state) == []         # held by the window
    with monkeypatch.context() as line:
        _home_goes_quiet(line, lambda reader, _kw: reader == "notify-owner-scan")
        assert _owner_tick(runner, began + 120, state) == []    # the home is silent from here on
    hosts("b")                                                  # the board is this gateway's computer's again,
    state = ow.WakeState(tmp_path / "wake.json")                # and the gateway was restarted
    woken = _owner_tick(runner, began + 65 * 60, state)
    assert len(woken) == 1 and "SECOND question" in woken[0]


@_TICKS
@pytest.mark.parametrize("board", ["still on its home", "back on this computer"])
def test_a_row_the_home_went_past_is_read_again_after_a_restart_wherever_the_board_is(hosts, monkeypatch, tmp_path, board):
    """Prism 58bdbbdfb860, 383f451b32fd, 252f4eef730f. The cursor was saved past a row the home could not read, the
    note that the row is owed was not, and only the scan on the home read such a row again: a restart, or the board
    coming back, lost its owner's wake for good."""
    from gateway import kanban_boomerang_wake as bw
    from gateway import kanban_owner_wake as ow
    monkeypatch.setattr(bw, "enabled", lambda: False)   # back here the wake would be a boomerang child's, not a turn
    _board_on_b_stale_copy_on_a(hosts)
    hosts("a")
    runner, owner = _gateway_with_an_owner_session(monkeypatch, tmp_path)
    hosts("b")
    bad, good = _blocked_for_input(owner, title="bad"), _blocked_for_input(owner, title="good")
    with kbc.connect_closing() as conn:
        conn.execute("UPDATE tasks SET title = CAST(X'FF41' AS TEXT) WHERE id = ?", (bad,))
    hosts("a")
    began = time.time()
    woken = _owner_tick(runner, began, ow.WakeState(tmp_path / "wake.json"))
    assert len(woken) == 1 and good in woken[0] and bad not in woken[0]
    hosts("b")
    with kbc.connect_closing() as conn:
        conn.execute("UPDATE tasks SET title = 'readable again' WHERE id = ?", (bad,))
    if board.startswith("still"):
        hosts("a")
    woken = _owner_tick(runner, began + 60, ow.WakeState(tmp_path / "wake.json"))       # a restarted gateway
    assert len(woken) == 1 and bad in woken[0]
    assert "owed" not in json.loads((tmp_path / "wake.json").read_text())


@_TICKS
def test_a_board_whose_file_is_gone_when_first_seen_is_named_and_keeps_what_it_got_through_a_restart(
        hosts, monkeypatch, tmp_path):
    """Prism 814c27c9bf25 and d7e00000a699. A listed board with no database file was passed over without a word,
    and the time a board was first seen and not read was kept in memory only: a repair of over 10 minutes, or a
    restart during any repair, lost the wakes of that time."""
    from gateway import kanban_owner_wake as ow
    _board_on_b_stale_copy_on_a(hosts)
    hosts("a")
    runner, owner = _gateway_with_an_owner_session(monkeypatch, tmp_path)
    hosts("b")
    kb.create_board("fresh", name="fresh")
    card = _blocked_for_input(owner, "fresh")
    with kbc.connect_closing(board="fresh") as conn:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    db = kb.kanban_db_path("fresh")
    db.rename(db.with_name("moved-away"))
    hosts("a")
    began = time.time()
    assert _owner_tick(runner, began, ow.WakeState(tmp_path / "wake.json")) == []
    assert "fresh" in runner._kanban_home_link.scans                        # the gateway is told, and pages it
    db.with_name("moved-away").rename(db)
    woken = _owner_tick(runner, began + 12 * 60, ow.WakeState(tmp_path / "wake.json"))  # a restarted gateway
    assert len(woken) == 1 and card in woken[0]


def test_a_first_scan_that_set_one_of_its_two_marks_looks_back_from_when_it_saw_the_board(hosts, monkeypatch):
    """Prism 18a91d6e6cc4. The first cursor was set, then the read for the comment floor failed: the board counted
    as read, and the floor was set at the end of the board by the scan that could read it."""
    from gateway import kanban_owner_wake as ow
    _board_on_b_stale_copy_on_a(hosts)
    hosts("b")
    card = _blocked_for_input("s1")
    began = time.time()
    with monkeypatch.context() as broken:
        broken.setattr(kb, "max_event_id", lambda conn: (_ for _ in ()).throw(OSError("cannot read")))
        one = ow.home_scan(_scan_state(), began)
    assert one["unread"] == {"default": began} and "default" in one["left_out"]
    two = ow.home_scan(_sent_again(one), began + 12 * 60)
    assert two["comment_floor"]["default"] == one["cursors"]["default"] and two["unread"] == {}
    assert card in _held_cards(two)


def test_what_the_classifier_reads_beside_a_row_costs_that_row_only(hosts, monkeypatch):
    """Prism 102a112defda. Only the event row was checked when it was read; a value the classifier added that
    cannot be sent took the whole board's scan back, at every tick."""
    from gateway import kanban_owner_wake as ow
    _board_on_b_stale_copy_on_a(hosts)
    hosts("b")
    bad, good = _blocked_for_input("s1", title="bad"), _blocked_for_input("s1", title="good")
    real = ow._classify_row

    def classify(kb_, conn, r, *rest):
        item = real(kb_, conn, r, *rest)
        if item is not None and r["task_id"] == bad:
            item["children"] = [{"id": "t_x", "status": b"\xff"}]
        return item
    with monkeypatch.context() as broken:
        broken.setattr(ow, "_classify_row", classify)
        one = json.loads(json.dumps(ow.home_scan(_scan_state(), time.time())))
    row, = one["left_out"]
    assert _held_cards(one) == {good} and row.startswith("default: event ")
    two = ow.home_scan(_sent_again(one), time.time())
    assert _held_cards(two) == {good, bad} and two["left_out"] == {}


def test_no_held_card_is_read_on_a_board_that_cannot_be_read_and_the_reads_stop_in_time(hosts, monkeypatch):
    """Prism f3a57f088acd. After the scan each held card was read again, also on a board the scan had just found
    locked: every such read waited for the board, the answer came after the asker stopped waiting, and the healthy
    boards' part was lost with it."""
    from gateway import kanban_owner_wake as ow
    _board_on_b_stale_copy_on_a(hosts)
    hosts("b")
    kb.create_board("locked", name="locked")
    for n in range(3):
        _blocked_for_input("s1", "locked", title=f"c{n}")
    for n in range(3):
        _blocked_for_input("s1", title=f"d{n}")
    state = ow.home_scan(_scan_state(), time.time())
    assert len(state["cards"]) == 6
    reads, real_read, real_open = [], ow.read_card, kb.connect_readonly

    def read(kb_, board, task):
        reads.append(board)
        time.sleep(0.3)  # health: allow HX013 -- the slow read is the behaviour under test
        return real_read(kb_, board, task)
    monkeypatch.setattr(ow, "read_card", read)
    monkeypatch.setattr(kb, "connect_readonly", lambda db_path=None, **kw: (_ for _ in ()).throw(
        OSError("cannot open")) if "locked" in str(db_path) else real_open(db_path=db_path, **kw))
    held = _sent_again(state)
    two = ow.home_scan(held, time.time())
    assert "locked" in two["left_out"] and reads == ["default"] * 3
    assert all(card["board"] == "default" for card in map(two["pending"].get, two["cards"]))
    del reads[:]
    three = ow.home_scan({**held, "within": 0.2}, time.time())
    late = [key for key in three["left_out"] if key.startswith("default: card ")]
    assert len(reads) < 3 and len(three["cards"]) == len(reads) and len(late) == 3 - len(reads)


def test_a_subscription_with_text_that_is_not_utf8_is_listed_with_the_rest_of_its_board(hosts):
    """Prism b3cd5b851aa2 said one such subscription leaves its board out of the notifier's answer. It does not: a
    board connection reads text that is not UTF-8 with the bad bytes replaced (``kanban_db._lossy_text``)."""
    from gateway import kanban_watchers_notifier as kwn
    _board_on_b_stale_copy_on_a(hosts)
    bad, healthy = _review_handoff_on_b(hosts, "bad row"), _review_handoff_on_b(hosts, "healthy")
    with kbc.connect_closing() as conn:
        conn.execute("UPDATE kanban_notify_subs SET user_id = CAST(X'FF' AS TEXT) WHERE task_id = ?", (bad,))
    listed = json.loads(json.dumps(kwn.home_pending(["default"], True)))
    assert [item["sub"]["task_id"] for item in listed["items"]] == [bad, healthy] and listed["left_out"] == {}


@_TICKS
def test_a_last_try_batch_its_home_cannot_claim_waits_for_the_other_last_try_batches(hosts, monkeypatch):
    """Prism a800353b72d6 and 3c0d9747087f. The tick for one last-try batch always took the first: while that
    one's card could not be read, no other last-try batch had its tick and no new batch was claimed, on any board.
    Now the others have their tick, and then a tick for all."""
    from gateway import kanban_watchers_notifier as kwn
    _board_on_b_stale_copy_on_a(hosts)
    stuck = _review_handoff_on_b(hosts, "its card cannot be read")
    healthy = _handoff_on_board("other")
    for board, task in (("default", stuck), ("other", healthy)):
        with kbc.connect_closing(board=board) as conn:
            last = conn.execute("SELECT MAX(id) FROM task_events WHERE task_id = ?", (task,)).fetchone()[0]
            dead = f"0:{last}:{int(time.time())}:1:{kwn.MAX_CLAIMS - 1}:{kwn._claim_host()}|999999999:1"
            with kb.write_txn(conn):
                conn.execute("UPDATE kanban_notify_subs SET last_event_id = ?, open_claim = ? WHERE task_id = ?",
                             (last, dead, task))
    with kbc.connect_closing() as conn:
        conn.execute("UPDATE tasks SET block_recurrences = 'bad' WHERE id = ?", (stuck,))
    hosts("a")
    chat = _one_gateway_tick(monkeypatch)
    for _ in range(2):
        chat = _one_gateway_tick(monkeypatch, chat.runner, chat)
    assert [text for _chat, text in chat.sent if healthy in text]
    hosts("b")
    fresh = _review_handoff_on_b(hosts, "a new batch")
    hosts("a")
    chat = _one_gateway_tick(monkeypatch, chat.runner, chat)
    assert [text for _chat, text in chat.sent if fresh in text]


# -- Prism round 2: order, nothing lost quietly ------------------------------------------------------------------------

def _two_handbacks_github_does_not_answer_for(ow, monkeypatch) -> dict:
    """Two PR handbacks on the default board, both owed after a first scan (GitHub says nothing): the answer."""
    monkeypatch.setattr(ow, "default_pr_health", lambda: lambda repo, number: None)
    with kbc.connect_closing() as conn:
        for n in (1, 2):
            card = kb.create_task(conn, title=f"handback {n}", assignee="alpha", session_id="s1")
            kb.claim_task(conn, card)
            kb.request_review(conn, card, summary=f"https://github.com/ANG-Ventures/hermes-agent/pull/{n}",
                              expected_run_id=kb.get_task(conn, card).current_run_id)
    one = ow.home_scan(_scan_state(), time.time())
    assert len(one["row_failures"]) == 2 and one["pending"] == {}
    return one


def test_new_rows_are_read_before_owed_rows_and_owed_rows_from_where_the_last_scan_stopped(hosts, monkeypatch):
    """Prism 2b6fc7bc1f76 and 383f451b32fd. The owed rows were read first, in the same order at every scan: while
    GitHub was slow they took the board's whole part, so a new event that needs no GitHub was never read, and
    neither was any owed row behind the first."""
    from gateway import kanban_owner_wake as ow
    _board_on_b_stale_copy_on_a(hosts)
    hosts("b")
    one = _two_handbacks_github_does_not_answer_for(ow, monkeypatch)
    fresh = _blocked_for_input("s1")
    reads: list = []

    def slow(repo, number):
        reads.append(number)
        time.sleep(0.6)  # health: allow HX013 -- the slow GitHub read is the behaviour under test
        return None
    monkeypatch.setattr(ow, "default_pr_health", lambda: slow)
    two = ow.home_scan(_sent_again(one, within=0.5), time.time())
    first, second = sorted(int(key.split("|")[1]) for key in one["row_failures"])
    assert _held_cards(two) == {fresh}                              # the new row first
    assert reads == [1] and two["resume"] == {"default": first}     # then one owed row, and the time was up
    three = ow.home_scan(_sent_again(two, within=0.5), time.time())
    assert reads == [1, 2] and three["resume"] == {"default": second}    # the other one's turn, not the first again


def test_the_held_cards_are_read_from_where_the_last_scan_stopped(hosts, monkeypatch):
    """Prism 80abb926f135. The held cards were read in the same order at every scan: a first card whose read took
    the time that was left kept every card behind it unread, at every tick."""
    from gateway import kanban_owner_wake as ow
    _board_on_b_stale_copy_on_a(hosts)
    hosts("b")
    for n in range(2):
        _blocked_for_input("s1", title=f"c{n}")
    one = ow.home_scan(_scan_state(), time.time())
    slow_key, behind = sorted(one["pending"])
    real = ow.read_card

    def read(kb_, board, task):
        if task == one["pending"][slow_key]["task_id"]:
            time.sleep(0.7)  # health: allow HX013 -- the slow read is the behaviour under test
            raise OSError("cannot read")
        return real(kb_, board, task)
    monkeypatch.setattr(ow, "read_card", read)
    two = ow.home_scan(_sent_again(one, within=0.4), time.time())
    assert two["cards"] == {} and two["resume"] == {"|card": slow_key}
    three = ow.home_scan(_sent_again(two, within=0.4), time.time())
    assert list(three["cards"]) == [behind]


@_TICKS
def test_a_wake_the_scan_on_the_home_queued_is_held_away_from_that_tick_on(hosts, monkeypatch, tmp_path):
    """Prism 11105f1490b6. Only the wakes held at the start of an away tick were marked: one queued by that tick's
    scan was saved without the mark, and aged out if the board was back before another away tick."""
    from gateway import kanban_owner_wake as ow
    _board_on_b_stale_copy_on_a(hosts)
    hosts("a")
    runner, owner = _gateway_with_an_owner_session(monkeypatch, tmp_path)
    state = ow.WakeState(tmp_path / "wake.json")
    hosts("b")
    task = _blocked_for_input(owner)
    hosts("a")
    began = time.time()
    assert len(_owner_tick(runner, began, state)) == 1
    hosts("b")
    with kbc.connect_closing() as conn:
        kb.unblock_task(conn, task)
        kb.claim_task(conn, task)
        assert kb.block_task(conn, task, reason="SECOND question", kind="needs_input")
    hosts("a")
    assert _owner_tick(runner, began + 60, state) == []         # queued by this tick's scan, held by the window
    hosts("b")                                                  # the board is back and the gateway was restarted
    woken = _owner_tick(runner, began + 65 * 60, ow.WakeState(tmp_path / "wake.json"))
    assert len(woken) == 1 and "SECOND question" in woken[0]


@_TICKS
def test_a_wake_held_here_when_the_board_starts_to_move_is_saved_as_held_away(hosts, monkeypatch, tmp_path):
    """A wake queued on this computer before a move is marked by the first tick that finds the board away, and that
    tick reads no board: the mark must be written then, or a gateway restarted during the move finds the wake
    unmarked when the board is back, and drops it as too old."""
    from gateway import kanban_boomerang_wake as bw
    from gateway import kanban_owner_wake as ow
    monkeypatch.setattr(bw, "enabled", lambda: False)   # here the wake would be a boomerang child's, not a turn
    a, _b = _board_on_b_stale_copy_on_a(hosts)
    hosts("a")
    there = kco.read_pointer(a)
    kco.pointer_path(a).unlink()                                # the board is still here
    runner, owner = _gateway_with_an_owner_session(monkeypatch, tmp_path)
    state = ow.WakeState(tmp_path / "wake.json")
    task = _blocked_for_input(owner)
    began = time.time()
    assert len(_owner_tick(runner, began, state)) == 1
    with kbc.connect_closing() as conn:
        kb.unblock_task(conn, task)
        kb.claim_task(conn, task)
        assert kb.block_task(conn, task, reason="SECOND question", kind="needs_input")
    assert _owner_tick(runner, began + 60, state) == []         # held by the window
    kco.write_pointer(a, kco.Pointer(kco.MOVING, there.home, "", "", there.epoch))
    assert _owner_tick(runner, began + 120, state) == []        # the move began; no board is read
    kco.pointer_path(a).unlink()                                # it was called off, and the gateway restarted
    woken = _owner_tick(runner, began + 65 * 60, ow.WakeState(tmp_path / "wake.json"))
    assert len(woken) == 1 and "SECOND question" in woken[0]


def test_a_default_board_without_its_file_is_named_and_looks_back_from_when_it_was_seen(hosts, monkeypatch):
    """Prism fa9dbba1d829. The default board is always listed, so one with no file and no cursor was taken for a
    board never made and passed over: when its file was back after the 10-minute look back, what waited was lost."""
    from gateway import kanban_owner_wake as ow
    _board_on_b_stale_copy_on_a(hosts)
    hosts("b")
    card = _blocked_for_input("s1")
    with kbc.connect_closing() as conn:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    db = kb.kanban_db_path("default")
    db.rename(db.with_name("moved-away"))
    began = time.time()
    one = json.loads(json.dumps(ow.home_scan(_scan_state(), began)))
    assert "default" in one["left_out"] and one["unread"] == {"default": began}
    db.with_name("moved-away").rename(db)
    two = ow.home_scan(_sent_again(one), began + 12 * 60)
    assert card in _held_cards(two) and two["unread"] == {}


def test_a_wake_that_cannot_be_saved_never_enters_what_this_computer_holds(hosts, monkeypatch, tmp_path):
    """Prism 814c27c9bf25 (carried). The scan on this computer checked the event row and not what the classifier
    added to it: an owed row whose wake cannot be encoded was cleared and queued, and from then on no checkpoint of
    the state could be written and no card was delivered, also after a restart."""
    from gateway import kanban_owner_wake as ow
    _board_on_b_stale_copy_on_a(hosts)
    hosts("b")
    card = _blocked_for_input("s1")
    with kbc.connect_closing() as conn:
        event = conn.execute("SELECT MAX(id) FROM task_events WHERE task_id = ? AND kind = 'blocked'", (card,)).fetchone()[0]
    real = ow._classify_row

    def classify(kb_, conn, r, *rest):
        item = real(kb_, conn, r, *rest)
        if item is not None:
            item["children"] = [{"id": "t_x", "status": b"\xff"}]
        return item
    state = ow.WakeState(tmp_path / "wake.json")
    state.cursors["default"] = state.comment_floor["default"] = event       # the home went past it: owed
    state.row_failures[f"default|{event}"] = 1
    with monkeypatch.context() as broken:
        broken.setattr(ow, "_classify_row", classify)
        assert ow.scan(state, time.time(), None) == 0
        assert state.pending == {} and state.row_failures == {f"default|{event}": 2}        # still owed
        state.write_owner_wake_state(time.time())
    assert ow.scan(state, time.time(), None) == 1 and state.row_failures == {}        # readable: queued, owed no more


@_TICKS
def test_a_gateway_and_a_home_of_different_versions_exchange_no_cursor(hosts, monkeypatch, tmp_path):
    """Prism ce5fe54b0160. A home with this change answered a gateway from before it with a cursor past a row that
    gateway keeps no record of: its restart lost the row's wake. Either side that does not say the record's version
    now gets the board left out, and no cursor moves."""
    from gateway import kanban_owner_wake as ow
    from gateway import kanban_owner_wake_away as owa
    from gateway import kanban_watchers_notifier as kwn
    _board_on_b_stale_copy_on_a(hosts)
    hosts("a")
    runner, owner = _gateway_with_an_owner_session(monkeypatch, tmp_path)
    hosts("b")
    bad = _blocked_for_input(owner, title="bad")
    with kbc.connect_closing() as conn:
        conn.execute("UPDATE tasks SET title = CAST(X'FF41' AS TEXT) WHERE id = ?", (bad,))
    older = {name: {} for name in owa._SCAN_STATE if name not in ("unread", "resume")}      # what main sends
    got = ow.home_scan(dict(older), time.time())
    assert {name: got[name] for name in older} == older and got["cards"] == {}
    assert got["left_out"] == {"": "board left out: gateway older than home"}
    hosts("a")
    state = ow.WakeState(tmp_path / "wake.json")
    monkeypatch.setattr(kwn, "_ask_home", lambda reader, pointer, **kw: {      # a home from before: no "record"
        **{name: {} for name in older}, "cursors": {"default": 99}, "cards": {}, "left_out": {}})
    assert _owner_tick(runner, time.time(), state) == []
    assert state.cursors == {} and list(runner._kanban_home_link.scans) == [""]     # nothing taken; counted as silent

# -- the state file, across an update and a rollback -------------------------------------------------------------------

_BEFORE = {"cursors": {"default": 7}, "comment_floor": {"default": 7}, "last_wake": {}, "red_seen": {},
           "comment_wake": {}, "moves_woken": {},
           "pending": {"default|t_1": {"board": "default", "task_id": "t_1", "home_sid": "s", "title": "t", "items": [
               {"event_id": 7, "kind": "blocked", "trigger": "needs_input", "queued_at": 1.0}]}}}


def test_a_state_file_from_before_loads_and_stays_one_a_gateway_from_before_reads(tmp_path):
    """An update, then a rollback, with no board ever away: the file keeps exactly the keys it had."""
    from gateway import kanban_owner_wake as ow
    path = tmp_path / "wake.json"
    path.write_text(json.dumps(_BEFORE))
    state = ow.WakeState(path)
    assert (state.cursors, state.comment_floor, state.pending) == (
        _BEFORE["cursors"], _BEFORE["comment_floor"], _BEFORE["pending"])
    assert state.row_failures == {} and state.unread == {}
    state.cursors["default"] = 8
    state.row_failures["default|9"] = 2         # failed in front of the cursor: this process's count, as before
    state.write_owner_wake_state(2.0)
    after = json.loads(path.read_text())
    assert set(after) == set(_BEFORE) and after["cursors"] == {"default": 8}


def test_what_is_owed_behind_a_cursor_is_saved_with_it_and_a_gateway_from_before_reads_the_rest(tmp_path):
    """A board that was away leaves up to three more keys; every key a gateway from before reads is as it writes it."""
    from gateway import kanban_owner_wake as ow
    path = tmp_path / "wake.json"
    path.write_text(json.dumps(_BEFORE))
    state = ow.WakeState(path)
    state.row_failures.update({"default|5": 3, "default|9": 1})
    state.unread["fresh"] = 4.0
    state.resume["default"] = 5
    state.pending["default|t_1"]["items"][0]["held_away"] = True
    state.write_owner_wake_state(2.0)
    doc = json.loads(path.read_text())
    assert doc["owed"] == {"default|5": 3} and doc["unread"] == {"fresh": 4.0} and doc["resume"] == {"default": 5}
    # Prism 7c00db498d55: the cursor a gateway from before reads stops in front of the oldest owed row
    assert doc["cursors"] == {"default": 4} and doc["reached"] == {"default": 7}
    assert {key: doc[key] for key in _BEFORE if key not in ("pending", "cursors")} == {
        k: v for k, v in _BEFORE.items() if k not in ("pending", "cursors")}
    again = ow.WakeState(path)
    assert again.cursors == {"default": 7}
    assert again.row_failures == {"default|5": 3} and again.unread == {"fresh": 4.0} and again.resume == {"default": 5}
    assert ow._Board.keeps(again.pending["default|t_1"]["items"][0], 1.0 + 10 * ow.PENDING_MAX_AGE_SECONDS)


def test_a_gateway_from_before_reads_a_file_with_an_owed_row_and_loses_no_wake(hosts, tmp_path):
    """Prism 7c00db498d55. The file had the cursor past an owed row and the row under a key a gateway from before
    does not read: after a rollback the row's wake was lost. Now that gateway reads again from the owed row (its
    wake, and the ones after it a second time). The run of main's own code on such a file is on the card."""
    from gateway import kanban_owner_wake as ow
    _board_on_b_stale_copy_on_a(hosts)
    hosts("b")
    cards = [_blocked_for_input("s1", title=f"c{n}") for n in range(3)]
    with kbc.connect_closing() as conn:
        events = [conn.execute("SELECT MAX(id) FROM task_events WHERE task_id = ? AND kind = 'blocked'",
                               (card,)).fetchone()[0] for card in cards]
    state = ow.WakeState(tmp_path / "wake.json")
    state.cursors["default"] = state.comment_floor["default"] = events[2]   # the scan got to the third,
    state.row_failures[f"default|{events[1]}"] = 1                          # past the second, which is owed
    state.write_owner_wake_state(time.time())
    doc = json.loads((tmp_path / "wake.json").read_text())
    assert doc["cursors"]["default"] == events[1] - 1 and doc["reached"] == {"default": events[2]}
    (tmp_path / "before.json").write_text(json.dumps({key: doc[key] for key in _BEFORE}))     # what it reads and keeps
    before = ow.WakeState(tmp_path / "before.json")
    ow.scan(before, time.time(), None)
    assert {card["task_id"] for card in before.pending.values()} == {cards[1], cards[2]}


def test_new_rows_and_owed_rows_take_turns_when_one_row_takes_the_boards_whole_part(hosts, monkeypatch):
    """Prism 814c27c9bf25 (round 3). With new rows always first, a new row at every scan that took the board's
    whole part kept an owed row unread for as long as new rows came."""
    from gateway import kanban_owner_wake as ow
    _board_on_b_stale_copy_on_a(hosts)
    hosts("b")
    owed = _blocked_for_input("s1", title="owed")
    with kbc.connect_closing() as conn:
        conn.execute("UPDATE tasks SET title = CAST(X'FF41' AS TEXT) WHERE id = ?", (owed,))
    state = ow.home_scan(_scan_state(), time.time())
    assert len(state["row_failures"]) == 1 and state["pending"] == {}
    with kbc.connect_closing() as conn:
        conn.execute("UPDATE tasks SET title = 'readable again' WHERE id = ?", (owed,))
    real = ow._classify_row

    def slow(*args):
        time.sleep(0.6)  # health: allow HX013 -- the slow classification is the behaviour under test
        return real(*args)
    monkeypatch.setattr(ow, "_classify_row", slow)
    new = []
    for _ in range(2):
        new.append(_blocked_for_input("s1", title="new"))
        state = ow.home_scan(_sent_again(state, within=0.5), time.time())
    assert _held_cards(state) == {new[0], owed}         # the new row, then the owed one; the second new row is next
    assert state["row_failures"] == {}


@pytest.mark.parametrize("deferred", ["while away", "before the move"])
def test_a_pinned_gateways_deferred_wake_fires_at_the_ceiling_while_the_board_is_away(hosts, monkeypatch, deferred):
    """Prism e30ac1527a8d: the home was sent this computer's pin with the wake, and refused its own board each tick.
    A wake deferred before the board moved keeps its pin here, and the home is not sent it."""
    import asyncio
    from types import SimpleNamespace

    from gateway import kanban_wake_defer as wd
    from gateway import kanban_watchers_notifier as kwn
    from hermes_cli import kanban_wakes

    a, _task = _board_on_b_stale_copy_on_a(hosts)
    task = _review_handoff_on_b(hosts)
    hosts("a")
    monkeypatch.delenv("HERMES_KANBAN_SANDBOX", raising=False)  # kanban-sandbox: off — it drops the pin under test; both homes are in tmp_path
    monkeypatch.setenv("HERMES_KANBAN_DB", str(a / "kanban.db"))
    assert kb.claim_pin() == str((a / "kanban.db").resolve())
    send, asked, sent, ended = kco._send, [], [], []

    def far(pointer, serve, payload, **kw):
        with monkeypatch.context() as there:        # the pin is this computer's, not the home's
            there.delenv("HERMES_KANBAN_DB")
            asked.append(payload["reader"])
            return send(pointer, serve, payload, **kw)

    async def wake(_runner, _adapter, _plat, row, *_a):
        sent.append(row["task_id"])

    async def finish(row, outcome, **_kw):
        ended.append(outcome)

    monkeypatch.setattr(kco, "_send", far)
    monkeypatch.setattr(wd, "wake_mode", lambda _runner: ("on", True))
    monkeypatch.setattr(wd, "prepare", lambda _runner: None)
    monkeypatch.setattr(wd, "_send_wake", wake)
    monkeypatch.setattr(kwn, "finish_pending", finish)
    monkeypatch.setattr(kwn, "_adapter_for_subscription", lambda *_a: object())
    monkeypatch.setattr(kanban_wakes, "gateway_op", lambda _op, _board, *, refs, **_kw: {"1": refs[0]})
    runner = SimpleNamespace(_wake_gate_profile=lambda *_a: "default")
    with monkeypatch.context() as then:
        if deferred == "before the move":
            then.setattr(kco, "away", lambda *_a: None)
        row = wd._state(runner).add(
            board="default", sub={"task_id": task, "platform": "discord", "chat_id": "c1", "conversation_id": "conv"},
            sub_profile=None, cursor=10**6, kinds=["review_requested"], text="t", reason="gate", owner="owner",
            home_sid=None, session_key="", event_ts=1, now=1000.0, wake_refs=[["w1", 1, 1]])
    assert ("db_pin" in row) == (deferred == "before the move")
    for now, fired in ((1001.0, 0), (1000.0 + wd.ceiling_seconds(), 1)):
        assert asyncio.run(wd._fire_due(runner, now, lambda _row: "still busy")) == fired
    assert asked == ["notify-wake-drop-reason"] * 2
    assert (sent, ended) == ([task], ["delivered"])
