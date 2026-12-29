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
            assert got["rows"] == [] and "bad row" in got["left_out"]["default"]
    assert _open_claim("default", task) == dead                 # no try was counted: the claim is as it was
    again = kwn.home_claim([item])
    assert [(row["i"], row["task"]["id"], [ev["kind"] for ev in row["events"]]) for row in again["rows"]] == [
        (0, task, ["review_requested"])] and again["left_out"] == {}


def test_a_value_that_cannot_be_sent_costs_its_board_only(hosts, monkeypatch):
    """Prism 465c0cb6f61f. A BLOB in one row made the whole answer fail to encode: every board's part was lost."""
    from gateway import kanban_watchers_notifier as kwn
    _board_on_b_stale_copy_on_a(hosts)
    healthy = _review_handoff_on_b(hosts)
    _handoff_on_board("garbled")
    with kbc.connect_closing(board="garbled") as conn:
        conn.execute("UPDATE kanban_notify_subs SET user_id = X'FF'")
    monkeypatch.setattr(kwn, "_board_slugs_once", lambda _kb: iter(["garbled", "default"]))
    listed = json.loads(json.dumps(kwn.home_pending(["default"], True)))        # what serve-reader prints
    assert [(item["board"], item["sub"]["task_id"]) for item in listed["items"]] == [("default", healthy)]
    assert list(listed["left_out"]) == ["garbled"]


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
        assert [(page[0], page[3]) for page in pages] == [("b-host", "sick")]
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
def test_a_card_the_scan_cannot_send_costs_its_board_only_and_the_gateway_is_told(hosts, monkeypatch, tmp_path):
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
    assert list(link.scans) == ["garbled"] and link.boards == {} and link.misses == 0
    wait_until(lambda: pages, what="the page for the board the scan leaves out")
    assert [(page[0], page[3], page[5]) for page in pages] == [("b-host", "garbled", True)]
    hosts("b")
    with kbc.connect_closing(board="garbled") as conn:
        conn.execute("UPDATE tasks SET title = 'readable again' WHERE id = ?", (bad,))
    hosts("a")
    chat = _one_gateway_tick(monkeypatch, runner)
    assert len(chat.woken) == 1 and bad in chat.woken[0]                    # its scan state had not moved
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
    monkeypatch.setattr(socket, "gethostname", lambda: "Mac-Studio.lan")    # the network it is on changed
    assert kco.guest_home(tmp_path) == ""
    monkeypatch.setattr(socket, "gethostname", lambda: "ci-box.lan")        # another computer is still a guest
    assert "not Mac-Studio.local" in kco.guest_home(tmp_path)
    # known to the fleet's registry by an alias only
    (tmp_path / "fleet").mkdir()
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
