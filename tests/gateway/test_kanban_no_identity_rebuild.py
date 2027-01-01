"""Wake delivery must not depend on the existence of the old file mirror."""
from gateway import kanban_boomerang_wake as bw, kanban_wake_queue as queue
from tests.gateway.test_kanban_boomerang_rows import entry
from tests.gateway.test_kanban_notifier_conversation import rig  # noqa: F401


def test_outcomes_without_mirror(request):
    board = request.getfixturevalue("rig")
    state = bw.BoomerangWakeState()
    for event in (1, 2):
        claim = entry(board, event)
        assert state.claim(claim["key"], claim)
    state.update_claim(claim["key"], state="terminal", outcome="approve")
    state.path.unlink(missing_ok=True)
    assert queue.claim_outcomes(None, board.tid, [1, 2, 3]) == {1: None, 2: "approve"}


def test_budgets_survive_without_mirror(request):
    board = request.getfixturevalue("rig")
    state = bw.BoomerangWakeState()
    first = dict(entry(board), row="blocked_assess")
    assert state.claim(first["key"], first)
    assert state.bump_retry(board.tid) == 1
    state.path.unlink(missing_ok=True)
    restarted = bw.BoomerangWakeState()
    second = dict(entry(board, 2), row="blocked_assess")
    assert restarted.claim(second["key"], second)
    assert (restarted.retries(board.tid), second["blocked_budget_exhausted"]) == (1, True)


def test_board_copy_does_not_carry_gateway_state(request, tmp_path):
    import sqlite3
    import tarfile
    from contextlib import closing

    from hermes_cli import kanban_transfer
    from tests.hermes_cli.kanban_records_board import switch

    board = request.getfixturevalue("rig")
    claim = dict(entry(board), home_sid="probe-private-payload")
    switch(board.home, owed_wakes="shadow")
    assert bw.BoomerangWakeState().claim(claim["key"], claim)
    assert board.sql("SELECT count(*) FROM boomerang_shadow") == [(1,)]
    switch(board.home, owed_wakes="on")
    state = bw.BoomerangWakeState()
    assert state.bump_retry(board.tid) == 1
    from gateway import kanban_owner_wake as owner
    scan = owner.runner_state(board.runner())
    scan.pending[board.tid] = {"text": "probe-pending-chat"}
    scan.prepare_checkpoint("default")
    archive = kanban_transfer.export_board("default", str(tmp_path / "out"))["archive"]
    with tarfile.open(archive) as bundle:
        member = next(m for m in bundle if m.name.endswith("/kanban.db"))
        snapshot = tmp_path / "snapshot.db"
        snapshot.write_bytes(bundle.extractfile(member).read())
    assert b"probe-private-payload" not in snapshot.read_bytes()
    assert b"probe-pending-chat" not in snapshot.read_bytes()
    with closing(sqlite3.connect(snapshot)) as conn:
        counts = {name: conn.execute(f"SELECT count(*) FROM {name}").fetchone()[0]
                  for name in ("owed_wakes", "boomerang_shadow", "boomerang_imports")}
    assert not any(counts.values()), counts

def test_control_uses_only_stored_chat(request, monkeypatch):
    import asyncio

    board = request.getfixturevalue("rig")
    runner = board.runner()
    params = dict(platform="telegram", chat_id="chat-1", chat_type="group", text="hello", user_id="member")
    import pytest
    monkeypatch.setattr(type(runner), "_live_chat_participants", lambda *a: pytest.fail("guessed"))
    assert asyncio.run(runner._deliver_control_wake(params))["delivered"]
    assert board.adapter.handled[0].source.user_id == "member"
    unknown = asyncio.run(runner._deliver_control_wake(dict(params, chat_id="missing")))
    assert not unknown["delivered"] and "conversation" in unknown["error"]
    assert len(board.adapter.handled) == 1
    assert board.store.lookup_by_session_key("agent:main:telegram:group:missing:member") is None
    board.tick()
    assert board.states() == [("delivered",)] and len(board.adapter.handled) == 2


def test_control_holds_stored_chat_when_routes_unread(request, monkeypatch):
    import asyncio

    board = request.getfixturevalue("rig")
    runner = board.runner()
    params = dict(platform="telegram", chat_id="chat-1", chat_type="group", text="hello", user_id="member")
    with monkeypatch.context() as m:
        m.setattr(board.store, "lookup_by_session_key", lambda key: None)
        m.setattr(board.store, "routes_unread", lambda: True)
        result = asyncio.run(runner._deliver_control_wake(params))
        assert not result["delivered"] and result["error"].startswith("StoredRouteUnread:")
        assert not board.adapter.handled
    assert asyncio.run(runner._deliver_control_wake(params))["delivered"]
    assert len(board.adapter.handled) == 1


def test_pending_import_counts_once(request, caplog):
    import logging
    from gateway import kanban_wake_defer as defer
    from hermes_cli import kanban_wakes
    from tests.gateway.test_kanban_wake_defer import _human_review_task

    board = request.getfixturevalue("rig")
    pending = board.runner()._kanban_pending_wakes
    for tid in (board.tid, _human_review_task(), _human_review_task()):
        sub = dict(task_id=tid, platform="telegram", chat_id="chat-1", chat_type="group")
        pending.add(board="default", sub=sub, sub_profile=None, cursor=100, kinds=["review_requested"],
                    text="review", reason="busy", owner="human:apollo", home_sid=None, session_key=board.entry.session_key,
                    event_ts=80, now=100)
    pending.write()
    kanban_wakes.import_pending(next(iter(pending.rows.values())), "default")
    assert board.states() == [("deferred",)]
    caplog.set_level(logging.INFO)
    defer.prepare(board.runner())
    assert board.states() == [("deferred",)] * 3
    assert "pending import: added=2 existing=1" in caplog.text
    defer.prepare(board.runner())
    assert board.states() == [("deferred",)] * 3
    assert "pending import: added=0 existing=3" in caplog.text


def test_retained_without_file(request):
    from hermes_cli import kanban_db as kb, kanban_db_connect as db

    board = request.getfixturevalue("rig")
    state = bw.BoomerangWakeState()
    claim = entry(board)
    assert state.claim(claim["key"], claim)
    report = dict(claim_key=claim["key"], parts=["turn"], turn="undelivered")
    state.update_claim(claim["key"], state="terminal", handback=("report", report))
    state.path.unlink(missing_ok=True)
    with db.connect_closing() as conn:
        assert kb.delete_task(conn, board.tid)
    assert bw.BoomerangWakeState().dead_letters()["report"]["turn"] == "undelivered"


def test_off_write_supersedes_row_mirror_without_restart(request):
    from gateway import kanban_owner_wake as owner
    from tests.hermes_cli.kanban_records_board import switch

    board = request.getfixturevalue("rig")
    state = owner.runner_state(board.runner())
    state.prepare_checkpoint("default")
    state.cursors["default"] = 42
    state.write_owner_wake_state(10)
    for mode in ("off", "shadow"):
        switch(board.home, owed_wakes=mode)
        state = owner.runner_state(board.runner())
        state.cursors["default"] += 8
        state.write_owner_wake_state(11)
        switch(board.home, owed_wakes="on")
        state.prepare_checkpoint("default")
        assert state.cursors == {"default": 50 if mode == "off" else 58}


def test_checkpoint_import(request, caplog):
    import logging
    from gateway import kanban_owner_wake as owner
    from tests.hermes_cli.kanban_records_board import switch

    board = request.getfixturevalue("rig")
    switch(board.home, owed_wakes="off")
    legacy = owner.runner_state(board.runner())
    legacy.cursors["default"] = 42
    legacy.pending[board.tid] = {"items": [{"event_id": 42}]}
    legacy.write_owner_wake_state(10)
    assert bw.BoomerangWakeState().bump_retry(board.tid) == 1
    switch(board.home, owed_wakes="on")
    caplog.set_level(logging.INFO)
    for _ in range(2):
        state = owner.runner_state(board.runner())
        state.prepare_checkpoint("default")
        assert state.cursors == {"default": 42} and state.pending == legacy.pending
        assert bw.BoomerangWakeState().retries(board.tid) == 1
        legacy.path.unlink(missing_ok=True)
        bw.state_path().unlink(missing_ok=True)
    assert caplog.text.count("owner checkpoint import: pending=1") == 1
    assert caplog.text.count("budget import: cards=1") == 1


def test_first_owner_scan_uses_checkpoint(request, monkeypatch):
    from gateway import kanban_owner_wake as owner
    from hermes_cli import kanban_wakes

    board = request.getfixturevalue("rig")
    saved = owner.runner_state(board.runner())
    saved.cursors = {"default": 42, "named": 21}
    kanban_wakes.local_owner_checkpoint("default", saved._serialize())
    runner = board.runner()
    seen = []
    monkeypatch.setattr(owner, "_scan_boards", lambda state, *args: seen.append(state.cursors.copy()))
    owner._scan_inputs(owner.runner_state(runner), 10, None, None, runner)
    assert seen == [saved.cursors]


def test_owner_checkpoint_only_on_default_claim(request, monkeypatch):
    import pytest
    from hermes_cli import kanban_db as kb, kanban_db_connect as db, kanban_wakes as wakes

    board = request.getfixturevalue("rig")
    kb.create_board("named")
    with db.connect_closing(board="named") as conn:
        tid = kb.create_task(conn, title="named", assignee="worker")
    args = dict(events=[(1, "completed")], recipient=board.cid, boot_id="boot",
                checkpoint=("default", "snapshot"))
    assert wakes.gateway_op("owner", "named", task_id=tid, **args)
    with db.connect_closing(board="named") as conn:
        assert wakes._checkpoint(conn, "default", "owner") is None

    with monkeypatch.context() as m:
        m.setattr(wakes, "claim", lambda *a, **kw: False)
        with pytest.raises(RuntimeError, match="wake claim changed"):
            wakes.gateway_op("owner", "default", task_id=board.tid, **args)
    assert wakes.local_owner_checkpoint("default", None) == (True, None)
    assert wakes.gateway_op("owner", "default", task_id=board.tid, **args)
    assert wakes.local_owner_checkpoint("default", None) == (True, "snapshot")


def test_owner_wake_without_mirror_is_delivered(request):
    from hermes_cli import kanban_wakes as wakes
    from tests.gateway.test_kanban_owed_wake_restart import block, scan

    board = request.getfixturevalue("rig")
    block(board)
    state = bw.BoomerangWakeState()
    claim = entry(board, 99)
    assert state.claim(claim["key"], claim)   # the board now answers reads by event
    state.update_claim(claim["key"], state="terminal", outcome="approve")
    state.path.unlink(missing_ok=True)
    _, claims = wakes.gateway_op("owner", "default", task_id=board.tid, recipient="other", boot_id="boot",
                                 events=[(98, "blocked"), (99, "blocked")], outcome_profile="default")
    assert claims == {"99": "approve"}
    assert scan(board) == 1 and len(board.adapter.handled) == 1
    assert board.sql(f"SELECT state FROM owed_wakes WHERE recipient='{board.cid}' AND cause_event_id<98") == [("delivered",)]


def test_named_board_retry_is_atomic(request):
    from hermes_cli import kanban_db as kb, kanban_db_connect as db

    board = request.getfixturevalue("rig")
    kb.create_board("named")
    with db.connect_closing(board="named") as conn:
        tid = kb.create_task(conn, title="named", assignee="worker")
    claim = dict(entry(board), task_id=tid, board="named", key=f"named|{tid}|1", row="crash_first_occurrence")
    state = bw.BoomerangWakeState()
    assert state.claim(claim["key"], claim)
    state.path.unlink(missing_ok=True)
    assert bw.BoomerangWakeState().retries(tid) == 1


def test_control_follows_merge(request):
    import asyncio
    from dataclasses import replace
    from hermes_cli import conversations

    board = request.getfixturevalue("rig")
    source = replace(board.entry.origin, user_id="survivor")
    survivor = board.store.get_or_create_session(source)
    cid = conversations.upsert(source, profile="default", session_key=survivor.session_key, session_id=survivor.session_id)
    assert conversations.merge(board.cid, cid)
    params = dict(platform="telegram", chat_id="chat-1", chat_type="group", text="hello", user_id="member")
    assert asyncio.run(board.runner()._deliver_control_wake(params))["delivered"]
    assert board.adapter.handled[0].source.user_id == "survivor"
