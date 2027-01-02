"""Wake delivery must not depend on the existence of the old file mirror."""
import pytest

from gateway import kanban_boomerang_wake as bw, kanban_wake_queue as queue
from tests.gateway.test_kanban_boomerang_rows import entry
from tests.gateway.test_kanban_notifier_conversation import rig  # noqa: F401


def _held_card(tid, *event_ids):
    """A held card as ``kanban_owner_wake._queue_row`` writes it."""
    return {"board": "default", "task_id": tid, "home_sid": "", "title": "", "items": [
        {"event_id": event_id, "kind": "blocked", "trigger": "needs_input"} for event_id in event_ids]}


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
    legacy.pending[board.tid] = _held_card(board.tid, 42)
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
    from tests.gateway.test_kanban_owed_wake_restart import block, scan

    board = request.getfixturevalue("rig")
    block(board)
    state = bw.BoomerangWakeState()
    claim = entry(board, 99)
    assert state.claim(claim["key"], claim)   # the board now answers reads by event
    state.update_claim(claim["key"], state="terminal", outcome="approve")
    state.path.unlink(missing_ok=True)
    assert queue.claim_outcomes("default", board.tid, [98, 99]) == {99: "approve"}
    state.path.unlink(missing_ok=True)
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


def test_control_uses_the_conversation_it_checked(request, monkeypatch):
    """The survivor is merged into a third member's conversation right after the check."""
    from dataclasses import replace
    from hermes_cli import conversations

    board = request.getfixturevalue("rig")
    ids = {}
    for name in ("survivor", "third"):
        route = board.store.get_or_create_session(replace(board.entry.origin, user_id=name))
        ids[name] = conversations.upsert(route.origin, profile="default", session_key=route.session_key,
                                         session_id=route.session_id)
    assert conversations.merge(board.cid, ids["survivor"])
    successor = conversations.successor

    def then_merge(*args, **kwargs):
        answer = successor(*args, **kwargs)
        assert answer and conversations.merge(ids["survivor"], ids["third"])
        return answer

    monkeypatch.setattr(conversations, "successor", then_merge)
    _control_to(board, "member")
    assert conversations.get(ids["survivor"]).conversation_id == ids["third"]
    assert [event.source.user_id for event in board.adapter.handled] == ["survivor"]


def _same_chat_route(board, **ids):
    """Another route in the asked chat, and the conversation that lists the asked member's old session under it."""
    from dataclasses import replace
    from hermes_cli import conversations

    asked = board.store.get_or_create_session(replace(board.entry.origin, user_id="asked"))
    other = board.store.get_or_create_session(replace(board.entry.origin, **ids))
    assert other.session_key != asked.session_key
    cid = conversations.upsert(other.origin, profile="default", session_key=other.session_key,
                               session_id=asked.session_id)
    assert conversations.of_session(asked.session_id, profile="default") == cid
    return cid


def _control_to(board, user_id):
    import asyncio

    params = dict(platform="telegram", chat_id="chat-1", chat_type="group", text="hello", user_id=user_id)
    return asyncio.run(board.runner()._deliver_control_wake(params))


def test_control_refuses_another_members_chat_in_the_same_group(request):
    """It lists the asked member's session and took in a third member's conversation, never the asked member's."""
    from gateway.config import Platform
    from gateway.routing_identity import StoredRouteGone
    from hermes_cli import conversations

    board = request.getfixturevalue("rig")
    cid = _same_chat_route(board, user_id="other")
    assert conversations.merge(board.cid, cid) and len(conversations.ids_for(cid)) == 2
    sub = dict(chat_id="chat-1", chat_type="group", thread_id="", user_id="asked", user_id_alt="", scope_id="")
    with pytest.raises(StoredRouteGone):
        board.runner()._control_source(Platform.TELEGRAM, board.adapter, sub, None)
    assert not _control_to(board, "asked")["delivered"] and not board.adapter.handled


def test_control_follows_the_member_to_their_new_key(request):
    """The member's route is keyed by their other id now; nothing was merged."""
    board = request.getfixturevalue("rig")
    _same_chat_route(board, user_id="asked", user_id_alt="asked-alt")
    assert _control_to(board, "asked")["delivered"]
    assert board.adapter.handled[0].source.user_id_alt == "asked-alt"


@pytest.mark.parametrize("platform, chat_id, shared, account", [
    ("signal", "group:G", "+15550100", "uuid-"), ("google_chat", "spaces/X", "a@x.test", "users/")])
def test_control_refuses_another_account_that_holds_the_members_shared_id(request, platform, chat_id, shared, account):
    """A phone number or a mail address moved to another account: it matches, the account ids (user_id_alt) do not."""
    from dataclasses import replace
    from gateway.config import Platform
    from gateway.routing_identity import StoredRouteGone
    from hermes_cli import conversations

    board, plat = request.getfixturevalue("rig"), Platform(platform)
    origin = replace(board.entry.origin, platform=plat, chat_id=chat_id, user_id=shared)
    asked, other = (board.store.get_or_create_session(replace(origin, user_id_alt=account + who)) for who in "ab")
    assert asked.session_key != other.session_key
    cid = conversations.upsert(other.origin, profile="default", session_key=other.session_key,
                               session_id=asked.session_id)
    assert conversations.of_session(asked.session_id, profile="default") == cid
    sub = dict(chat_id=chat_id, chat_type="group", thread_id="", user_id=shared, user_id_alt=account + "a", scope_id="")
    with pytest.raises(StoredRouteGone):
        board.runner()._control_source(plat, board.adapter, sub, None)


def test_control_refuses_the_same_ids_when_the_slack_workspace_is_unknown(request):
    """Two Slack workspaces can share a channel id and a user id: matching ids do not show whose conversation it is."""
    from dataclasses import replace
    from gateway.config import Platform
    from gateway.routing_identity import StoredRouteGone
    from hermes_cli import conversations

    board = request.getfixturevalue("rig")
    origin = replace(board.entry.origin, platform=Platform.SLACK, user_id="asked", scope_id=None)
    asked = board.store.get_or_create_session(origin)
    other = board.store.get_or_create_session(replace(origin, scope_id="T_TWO"))
    assert other.session_key != asked.session_key
    cid = conversations.upsert(other.origin, profile="default", session_key=other.session_key,
                               session_id=asked.session_id)
    assert conversations.of_session(asked.session_id, profile="default") == cid
    sub = dict(chat_id="chat-1", chat_type="group", thread_id="", user_id="asked", user_id_alt="", scope_id="")
    with pytest.raises(StoredRouteGone):
        board.runner()._control_source(Platform.SLACK, board.adapter, sub, None)


def test_control_refuses_a_chat_that_only_resumed_the_session(request):
    """An unrelated merge into the chat that now runs the asked route's session proves nothing about that route."""
    import asyncio
    from dataclasses import replace
    from hermes_cli import conversations

    board = request.getfixturevalue("rig")
    asked = board.store.get_or_create_session(replace(board.entry.origin, chat_id="asked"))
    other = board.store.get_or_create_session(replace(board.entry.origin, chat_id="other"))
    resumed = conversations.upsert(other.origin, profile="default", session_key=other.session_key,
                                   session_id=asked.session_id)   # /resume of it in another chat
    assert conversations.merge(board.cid, resumed)
    assert conversations.of_session(asked.session_id, profile="default") == resumed
    params = dict(platform="telegram", chat_id="asked", chat_type="group", text="hello", user_id="member")
    answer = asyncio.run(board.runner()._deliver_control_wake(params))
    assert not answer["delivered"] and "no live conversation" in answer["error"], answer
    assert not board.adapter.handled


def _converse(board, session_id=None, **ids):
    """A member's route in chat-1 and its conversation, which runs *session_id* (else the route's own)."""
    from dataclasses import replace
    from hermes_cli import conversations

    route = board.store.get_or_create_session(replace(board.entry.origin, **ids))
    return route, conversations.upsert(route.origin, profile="default", session_key=route.session_key,
                                       session_id=session_id or route.session_id)


@pytest.mark.parametrize("merged", [True, False])
def test_control_refuses_a_shared_id_over_the_session_history(request, merged):
    """Two other members resumed the asked route's session. A third conversation carries the asked id, but never ran
    that session: neither it nor they are proven to be the asked member."""
    from dataclasses import replace
    from hermes_cli import conversations

    board = request.getfixturevalue("rig")
    asked = board.store.get_or_create_session(replace(board.entry.origin, user_id="asked"))
    _converse(board, user_id="asked", user_id_alt="asked-alt")
    _, second = _converse(board, asked.session_id, user_id="second")
    _, third = _converse(board, asked.session_id, user_id="third")
    if merged:
        assert conversations.merge(third, second)
    answer = _control_to(board, "asked")
    assert not answer["delivered"] and "no live conversation" in answer["error"], answer
    assert not board.adapter.handled


@pytest.mark.parametrize("released", [True, False])
def test_control_refuses_an_id_alone_without_a_route_at_the_asked_key(request, released):
    """No route is left at the asked key (none was ever saved there, or its conversation gave it up), so no session
    links the address to the conversation that carries the id now."""
    from dataclasses import replace
    from hermes_cli import conversations

    board = request.getfixturevalue("rig")
    if released:
        key = board.entry.session_key.replace(":member", ":asked")
        conversations.upsert(replace(board.entry.origin, user_id="asked"), profile="default", session_key=key, session_id="s")
        conversations.release(key, profile="default", session_id="s")
    _converse(board, user_id="asked", user_id_alt="asked-alt")
    answer = _control_to(board, "asked")
    assert not answer["delivered"] and answer["error"].startswith("StoredRouteGone:"), answer
    assert not board.adapter.handled


def test_control_refuses_an_id_that_two_accounts_hold(request):
    """One of them resumed the asked route's session: that does not tell whose the address is."""
    from dataclasses import replace

    board = request.getfixturevalue("rig")
    asked = board.store.get_or_create_session(replace(board.entry.origin, user_id="asked"))
    _converse(board, user_id="asked", user_id_alt="account-a")
    _converse(board, asked.session_id, user_id="asked", user_id_alt="account-b")
    answer = _control_to(board, "asked")
    assert not answer["delivered"] and "no live conversation" in answer["error"], answer
    assert not board.adapter.handled


@pytest.mark.parametrize("match, platform, scope", [("user_id", "telegram", None), ("guild_id", "slack", "T_ONE")])
def test_control_looks_up_the_profile_as_a_message_of_the_member_does(request, monkeypatch, match, platform, scope):
    """A profile route can name the member, or a workspace that only the adapter knows here."""
    from dataclasses import replace
    from types import SimpleNamespace
    from gateway import run
    from gateway.config import Platform
    from gateway.profile_routing import ProfileRoute
    from hermes_cli import conversations

    board, plat = request.getfixturevalue("rig"), Platform(platform)
    runner = board.runner()
    runner.config = SimpleNamespace(multiplex_profiles=True, profile_routes=[
        ProfileRoute(name="r", platform=platform, profile="ops", **{match: scope or "asked"})])
    monkeypatch.setattr(run, "_multiplex_profile_homes", lambda config: [("default", board.home), ("ops", board.home)])
    origin = replace(board.entry.origin, platform=plat, user_id="asked", scope_id=scope, guild_id=scope)
    assert runner._profile_name_for_source(origin) == "ops"
    route = board.store.get_or_create_session(replace(origin, profile="ops"))
    conversations.upsert(route.origin, profile="ops", session_key=route.session_key, session_id=route.session_id)
    board.adapter.scope_id_for_chat = lambda chat_id: scope
    sub = dict(chat_id="chat-1", chat_type="group", thread_id="", user_id="asked", user_id_alt="", scope_id="")
    source, _ = runner._control_source(plat, board.adapter, sub, None)
    assert (source.profile, source.user_id, source.scope_id) == ("ops", "asked", scope)
    with pytest.raises(Exception, match="no live conversation"):   # another member is not routed to that profile
        runner._control_source(plat, board.adapter, dict(sub, user_id="other"), None)


@pytest.mark.parametrize("capped", ["default", "ops"])
def test_the_contention_gate_weighs_the_profile_that_runs_the_wake(request, monkeypatch, capped):
    """Only the adapter knows the Slack workspace that routes this chat to ``ops``."""
    import asyncio
    from dataclasses import replace
    from types import SimpleNamespace
    from gateway import kanban_watchers, run
    from gateway.config import Platform
    from gateway.profile_routing import ProfileRoute
    from hermes_cli import conversations

    board = request.getfixturevalue("rig")
    runner = board.runner()
    runner.config = SimpleNamespace(multiplex_profiles=True, profile_routes=[
        ProfileRoute(name="r", platform="slack", profile="ops", guild_id="T_ONE")])
    monkeypatch.setattr(run, "_multiplex_profile_homes", lambda config: [("default", board.home), ("ops", board.home)])
    monkeypatch.setattr(kanban_watchers, "_wake_downgrade_reason",
                        lambda runner, profile, human: "capped" if profile == capped else None)
    route = board.store.get_or_create_session(replace(
        board.entry.origin, platform=Platform.SLACK, scope_id="T_ONE", guild_id="T_ONE", profile="ops"))
    conversations.upsert(route.origin, profile="ops", session_key=route.session_key, session_id=route.session_id)
    board.adapter.scope_id_for_chat = lambda chat_id: "T_ONE"
    monkeypatch.setattr(runner, "_kanban_route_adapter", lambda platform, profile: board.adapter, raising=False)
    answer = asyncio.run(runner._deliver_control_wake(dict(
        platform="slack", chat_id="chat-1", chat_type="group", user_id=board.entry.origin.user_id, text="wake")))
    assert (answer["delivered"], answer.get("downgraded")) == ((False, "capped") if capped == "ops" else (True, None)), answer


def test_an_unreadable_checkpoint_keeps_every_pending_wake(request):
    """Its first parts can be read and a later one cannot: none of it replaces what the file has."""
    import json
    from gateway import kanban_owner_wake as owner
    from hermes_cli import kanban_wakes

    board = request.getfixturevalue("rig")
    state = owner.runner_state(board.runner())
    state.prepare_checkpoint("default")
    state.cursors["default"], state.pending[board.tid] = 42, _held_card(board.tid, 42)
    state.write_owner_wake_state(10)
    bad = {"rows": True, "cursors": {"default": 99}, "pending": {}, "last_wake": {"task": "invalid"}}
    kanban_wakes.local_owner_checkpoint("default", json.dumps(bad))
    for cursor in (43, 44):   # the next write also replaces the bad copy
        state = owner.runner_state(board.runner())
        state.prepare_checkpoint("default")
        assert (state.cursors, list(state.pending)) == ({"default": cursor - 1}, [board.tid])
        state.cursors["default"] = cursor
        state.write_owner_wake_state(11)
        assert list(json.loads(state.path.read_text())["pending"]) == [board.tid]


@pytest.mark.parametrize("bad", [{"pending": []}, {"cursors": []}, {"owed": [], "reached": {"default": 120}}])
@pytest.mark.parametrize("file", [True, False])
def test_an_empty_list_in_the_checkpoint_does_not_read_as_nothing_held(request, bad, file):
    """A list parses as an empty map: it took the file's held wakes and position away without an error."""
    import json
    from gateway import kanban_owner_wake as owner
    from hermes_cli import kanban_wakes

    board = request.getfixturevalue("rig")
    held = {board.tid: _held_card(board.tid, 42)}
    if file:
        state = owner.runner_state(board.runner())
        state.prepare_checkpoint("default")
        state.cursors["default"], state.pending = 42, held
        state.write_owner_wake_state(10)
    saved = {"rows": True, "cursors": {"default": 99}, "pending": held, **bad}
    kanban_wakes.local_owner_checkpoint("default", json.dumps(saved))
    state = owner.runner_state(board.runner())
    state.prepare_checkpoint("default")
    if file:
        assert (state.cursors, state.pending) == ({"default": 42}, held)
    else:   # the parts that can be read are all there is
        assert (state.cursors, state.pending) == (saved["cursors"] or {}, saved["pending"] or {})


@pytest.mark.parametrize("bad", ["last_wake", "owed"])
def test_wakes_only_in_a_partly_unreadable_checkpoint_survive_a_missing_file(request, caplog, bad):
    """Without the file nothing else has the held wake: it is kept, and is still there after the next write."""
    import json
    from gateway import kanban_owner_wake as owner
    from hermes_cli import kanban_wakes

    board = request.getfixturevalue("rig")
    saved = {"rows": True, "cursors": {"default": 50}, "reached": {"default": 60}, bad: {"x": "invalid"},
             "pending": {board.tid: _held_card(board.tid, 50)}}
    kanban_wakes.local_owner_checkpoint("default", json.dumps(saved))
    for floor in (1, 2):
        state = owner.runner_state(board.runner())
        assert floor == 2 or not state.path.exists()
        state.prepare_checkpoint("default")
        # ``reached`` is past the rows still owed; without them the scan starts again from the older position.
        assert (state.cursors, list(state.pending)) == ({"default": 50}, [board.tid])
        state.comment_floor["default"] = floor
        state.write_owner_wake_state(11)
    assert caplog.text.count("owner checkpoint partly unreadable") == 1
    assert json.loads(kanban_wakes.local_owner_checkpoint("default", None)[1])["pending"] == saved["pending"]


@pytest.mark.parametrize("bad", [
    {"last_wake": {"x": "invalid"}}, {"comment_floor": {"default": None}}, {"owed": {"default|41": "x"}, "reached": {"default": 60}},
    {"cursors": {"default": "x"}}, {"pending": []}], ids=lambda bad: next(iter(bad)))
@pytest.mark.parametrize("copy", ["none", "newer", "older"])
def test_a_state_file_with_one_unreadable_part_keeps_the_others(request, caplog, bad, copy):
    """It raised out of ``runner_state``, so no owner wake went out until someone repaired the file. An *older* board
    copy is one that a gateway with the switch off has written the file after."""
    import json
    from gateway import kanban_owner_wake as owner
    from hermes_cli import kanban_wakes

    board = request.getfixturevalue("rig")
    here, there = ({tid: _held_card(tid, 42)} for tid in (board.tid, "t_copy"))
    path = owner.state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    saved = {"rows": copy == "newer", "cursors": {"default": 42}, "pending": here, **bad}
    path.write_text(json.dumps(saved))
    if copy != "none":
        kanban_wakes.local_owner_checkpoint("default", json.dumps({"rows": True, "cursors": {"default": 30}, "pending": there}))
    state = owner.runner_state(board.runner())
    assert f"cannot read ['{next(iter(bad))}']" in caplog.text
    kept = ({} if "cursors" in bad else {"default": 42}, {} if "pending" in bad else here)
    assert (state.cursors, state.pending) == kept
    state.prepare_checkpoint("default")
    # The copy also replaces an off gateway's file when that one lost what it held, or how far it had read.
    from_copy = copy == "newer" or copy == "older" and bad.keys() & {"cursors", "pending"}
    assert (state.cursors, state.pending) == (({"default": 30}, there) if from_copy else kept)
    state.cursors["default"] = 70
    state.write_owner_wake_state(11)
    caplog.clear()
    again = owner.runner_state(board.runner())
    assert (again.cursors, again.pending, caplog.text) == ({"default": 70}, state.pending, "")


def test_an_unreadable_file_and_copy_give_what_either_can_say(request):
    import json
    from gateway import kanban_owner_wake as owner
    from hermes_cli import kanban_wakes

    board = request.getfixturevalue("rig")
    held = {board.tid: _held_card(board.tid, 42)}
    path = owner.state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"rows": True, "cursors": {"default": "x"}, "pending": held}))
    kanban_wakes.local_owner_checkpoint("default", json.dumps({"rows": True, "cursors": {"default": 42}, "pending": []}))
    state = owner.runner_state(board.runner())
    state.prepare_checkpoint("default")
    assert (state.cursors, state.pending) == ({"default": 42}, held)


_ITEMS = {n: _held_card("t_held", n) for n in (20, 41, 50)}


@pytest.mark.parametrize("file, saved, expected", [
    # Prism c103ab8998de: the copy's position is past a wake (42) that only its unreadable part held.
    ({"cursors": {"default": 30}, "pending": {"t_f": _ITEMS[20], "t_bad": None}},
     {"cursors": {"default": 60}, "pending": []}, ({"default": 30}, {"t_f": _ITEMS[20]})),
    # The other way round: the file is the newer one, and the copy's held wakes do not replace its own.
    ({"cursors": {"default": 42}, "pending": {"t_f": _ITEMS[41], "t_bad": None}},
     {"cursors": {"default": "x"}, "pending": {"t_c": _ITEMS[20]}},
     ({"default": 42}, {"t_f": _ITEMS[41], "t_c": _ITEMS[20]})),
    # Prism 56d7ddc71eae: ``reached`` is past a wake (50) that was queued and not delivered.
    (None, {"cursors": {"default": 40}, "reached": {"default": 60}, "owed": {"default|41": 1}, "pending": []},
     ({"default": 40}, {})),
    # Prism 0eea5dcf42b8: a key of ``owed`` is read only when its board has a cursor.
    (None, {"cursors": {"default": 50}, "owed": {"default|abc": 1}, "pending": {"t_c": _ITEMS[50]}},
     ({"default": 50}, {"t_c": _ITEMS[50]})),
    ({"cursors": {"default": 50}, "owed": {"default|abc": 1}, "pending": {"t_f": _ITEMS[50]}}, None,
     ({"default": 50}, {"t_f": _ITEMS[50]})),
    ({"cursors": {"default": 50}, "owed": {"default|41": float("inf")}, "pending": {"t_f": _ITEMS[50]}}, None,
     ({"default": 50}, {"t_f": _ITEMS[50]})),
    ({"cursors": {"default": 40}, "reached": {"default": 60}, "owed": {"default|41": 1}, "pending": []}, None,
     ({"default": 40}, {})),
    # Prism 61e48912b743: both hold the card, each with an event (20, 41) that the other does not have.
    ({"cursors": {"default": 42}, "pending": {"t_held": _held_card("t_held", 30, 41), "t_bad": None}},
     {"cursors": {"default": "x"}, "pending": {"t_held": _held_card("t_held", 20, 30)}},
     ({"default": 42}, {"t_held": _held_card("t_held", 20, 30, 41)})),
    # Prism 56d7ddc71eae: a card or an event that is none costs itself only, and the copy's are taken with the rest.
    ({"cursors": {"default": 50}, "pending": {"t_f": _ITEMS[50], "t_bad": None}}, None,
     ({"default": 50}, {"t_f": _ITEMS[50]})),
    (None, {"cursors": {"default": 40}, "reached": {"default": 60}, "owed": {"default|41": 1},
            "pending": {"t_c": {**_ITEMS[50], "items": [None, {"event_id": 41}, *_ITEMS[50]["items"]]}, "t_bad": {"items": []}}},
     ({"default": 40}, {"t_c": _ITEMS[50]})),
    ({"cursors": {"default": 50}, "pending": {"t_f": _ITEMS[50], "t_bad": None}},
     {"cursors": {"default": 42}, "pending": {"t_bad": _ITEMS[41]}}, ({"default": 42}, {"t_bad": _ITEMS[41]})),
    # The same finding: True and 1 are one dictionary key, so the file's event replaced the copy's event 1.
    ({"cursors": {"default": 42}, "pending": {"t_held": {
        **_held_card("t_held", 30), "items": [{"event_id": True, "kind": "bad", "trigger": "bad"}, *_held_card("t_held", 30)["items"]]}}},
     {"cursors": {"default": 42}, "pending": {"t_held": _held_card("t_held", 1), "t_bad": None}},
     ({"default": 42}, {"t_held": _held_card("t_held", 1, 30)})),
    # Prism 65d88970aa19, aa366dfa821b: only the comment floor is damaged, so the newer of the two still counts.
    *[({"rows": True, "cursors": {"default": 42}, "pending": {}},
       {"cursors": {"default": 50, "new": 7}, "pending": {"t_held": _ITEMS[50]}, "comment_floor": floor},
       ({"default": 50, "new": 7}, {"t_held": _ITEMS[50]})) for floor in ([], {"default": None})],
    *[({"cursors": {"default": 50, "new": 7}, "pending": {"t_held": _ITEMS[50]}, "comment_floor": floor},
       {"cursors": {"default": 42}, "pending": {}},
       ({"default": 50, "new": 7}, {"t_held": _ITEMS[50]})) for floor in ([], {"default": None})],
], ids=["copy-lost-pending", "copy-lost-cursors", "reached-past-pending", "copy-owed-key", "file-owed-key",
        "file-owed-infinity", "file-reached-past-pending", "card-in-both", "file-bad-card", "copy-bad-events",
        "file-bad-card-from-copy", "event-id-true", "newer-copy-floor-list",
        "newer-copy-floor-value", "newer-file-floor-list", "newer-file-floor-value"])
def test_a_partly_unreadable_state_never_skips_a_held_wake(request, file, saved, expected):
    import json
    from gateway import kanban_owner_wake as owner
    from hermes_cli import kanban_wakes

    board = request.getfixturevalue("rig")
    path = owner.state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    if file:
        path.write_text(json.dumps(file))
    if saved:
        kanban_wakes.local_owner_checkpoint("default", json.dumps({"rows": True, **saved}))
    state = owner.runner_state(board.runner())
    state.prepare_checkpoint("default")
    assert (state.cursors, state.pending) == expected


def _named_board(slug):
    from hermes_cli import kanban_db as kb, kanban_db_connect as db

    kb.create_board(slug)
    with db.connect_closing(board=slug) as conn:
        return kb.create_task(conn, title=slug, assignee="worker")


def _claim_on(board, slug, tid, event=1, **fields):
    return dict(entry(board, event), task_id=tid, board=slug, key=f"{slug}|{tid}|{event}", **fields)


def test_a_renamed_board_keeps_its_spent_retries(request):
    import json
    from hermes_cli import kanban_db as kb

    board = request.getfixturevalue("rig")
    tid = _named_board("old")
    state = bw.BoomerangWakeState()
    first = _claim_on(board, "old", tid, row="crash_first_occurrence")
    assert state.claim(first["key"], first) and state.retries(tid) == 1
    kb.board_dir("old").rename(kb.board_dir("old").with_name("current"))
    aliases = kb.board_aliases_path()
    aliases.write_text(json.dumps({"old": "current"}))
    second = _claim_on(board, "current", tid, 2)
    state = bw.BoomerangWakeState()
    assert state.claim(second["key"], second)
    here = entry(board, 3)
    assert state.claim(here["key"], here)
    assert bw.BoomerangWakeState().retries(tid) == 1
    # A counter of another card, written under the old name, joins the same snapshot.
    from hermes_cli import kanban_db_connect as db
    with db.connect_closing(board="current") as conn:
        later = kb.create_task(conn, title="later", assignee="worker")
    third = _claim_on(board, "old", later, 4, row="crash_first_occurrence")
    assert bw.BoomerangWakeState().claim(third["key"], third)
    fresh = bw.BoomerangWakeState()
    assert (fresh.retries(tid), fresh.retries(later)) == (1, 1)
    assert set(fresh.claims()) == {first["key"], second["key"], here["key"], third["key"]}


def test_a_resumed_old_import_keeps_a_named_boards_spent_retries(request):
    """Older code marked a board after its claims alone. Interrupted before ``default``, it left a mark without budgets."""
    import json
    from gateway.kanban_watchers_notifier import claimant_id
    from tests.hermes_cli.kanban_records_board import switch
    from hermes_cli import kanban_wakes as wakes

    board = request.getfixturevalue("rig")
    tid = _named_board("ops")
    switch(board.home, owed_wakes="off")
    claim = _claim_on(board, "ops", tid)
    assert bw.BoomerangWakeState().claim(claim["key"], claim)
    assert bw.BoomerangWakeState().bump_retry(tid) == 1
    old = dict(profile="default", boot=claimant_id(), importing=True)
    wakes.gateway_op("boom_write", "ops", **old,
                     changes=[[tid, 1, None, dict(claim=dict(claim), handbacks={}, dead_letters={}, attempts=1)]])
    assert wakes.gateway_op("boom_read", "ops", profile="default")[2] is None
    assert wakes.gateway_op("boom_read", "default", profile="default") is None
    switch(board.home, owed_wakes="on")
    for _ in range(2):   # the import, and a start after it
        state = bw.BoomerangWakeState()
        assert state.retries(tid) == 1 and set(state.claims()) == {claim["key"]}
        assert json.loads(state.path.read_text())["retries"] == {tid: 1}
    wakes.gateway_op("boom_write", "ops", **old, changes=[], budgets={})   # a resumed import only fills a gap
    assert bw.BoomerangWakeState().retries(tid) == 1


def test_a_resumed_import_lists_a_board_whose_counter_only_its_checkpoint_has(request):
    """``default`` came back from a board copy, which carries no import mark, and the mirror is gone: the archive
    names the board by a closed claim, and nothing but the board's own checkpoint has the counter."""
    board = request.getfixturevalue("rig")
    tid = _named_board("ops")
    state = bw.BoomerangWakeState()
    claim = _claim_on(board, "ops", tid, row="crash_first_occurrence")
    assert state.claim(claim["key"], claim)
    state.update_claim(claim["key"], state="terminal", outcome="retry")
    assert bw.BoomerangWakeState().retries(tid) == 1
    board.sql("DELETE FROM boomerang_imports")
    board.sql("DELETE FROM wake_checkpoints")
    state.path.unlink()
    for _ in range(2):   # the import, and a start after it
        assert bw.BoomerangWakeState().retries(tid) == 1


def test_a_resumed_import_lists_a_board_whose_open_claim_only_its_rows_have(request):
    """As above, for a helper that still runs and for a report still to send: no file has them, only the board's rows."""
    board = request.getfixturevalue("rig")
    running, reported = _named_board("ops"), _named_board("lab")
    state = bw.BoomerangWakeState()
    still = _claim_on(board, "ops", running, 2)
    for claim in (_claim_on(board, "ops", running), still, _claim_on(board, "lab", reported)):
        assert state.claim(claim["key"], claim)
        if claim is not still:
            state.update_claim(claim["key"], state="terminal", outcome="approve")
    report = dict(claim_key=claim["key"], parts=["turn"], turn="undelivered")
    state.update_claim(claim["key"], state="terminal", handback=("report", report))
    assert still["key"] in state.claims() and set(state.handbacks()) == {"report"}
    board.sql("DELETE FROM boomerang_imports")
    board.sql("DELETE FROM wake_checkpoints")
    state.path.unlink()
    for _ in range(2):   # the import, and a start after it
        fresh = bw.BoomerangWakeState()
        assert still["key"] in fresh.claims() and set(fresh.handbacks()) == {"report"}


def test_a_report_settled_in_the_files_stays_settled_when_the_import_mark_is_lost(request):
    """The file without the rows' mark was written with the switch off: it, not the older rows, says what is owed.
    The report of a deleted card, which only its board has (``lab``), is kept."""
    from hermes_cli import kanban_db as kb, kanban_db_connect as db
    from tests.hermes_cli.kanban_records_board import switch

    board = request.getfixturevalue("rig")
    state = bw.BoomerangWakeState()
    for slug, tid in (("default", board.tid), ("ops", _named_board("ops"))):
        for event, did in ((1, "settled"), (2, "owed")):
            claim = _claim_on(board, slug, tid, event)
            assert state.claim(claim["key"], claim)
            report = dict(claim_key=claim["key"], parts=["turn"], turn="text")
            state.update_claim(claim["key"], state="terminal", outcome="approve", handback=(f"{slug}-{did}", report))
    closed = _claim_on(board, "lab", _named_board("lab"))
    assert state.claim(closed["key"], closed)
    state.update_claim(closed["key"], state="terminal", outcome="approve")
    with db.connect_closing(board="lab") as conn:
        gone = kb.create_task(conn, title="gone", assignee="worker")
    _retire_report(board, "lab", gone)
    switch(board.home, owed_wakes="off")
    files = bw.BoomerangWakeState()
    assert set(files.handbacks()) == {"default-settled", "default-owed", "ops-settled", "ops-owed", "kept"}
    files.drop_handback("kept")
    for slug in ("default", "ops"):
        files.drop_handback(f"{slug}-settled")
    board.sql("DELETE FROM boomerang_imports")
    switch(board.home, owed_wakes="on")
    for _ in range(2):   # the import, and a start after it
        fresh = bw.BoomerangWakeState()
        assert set(fresh.handbacks()) == {"default-owed", "ops-owed"} and set(fresh.dead_letters()) == {"kept"}


def test_a_report_the_files_never_had_is_kept_when_the_import_mark_is_lost(request):
    """The mirror was lost and a write with the switch off made a new one: a report or a running helper that it does
    not name did not end, it is only in the rows. The archive names the board ``ops`` by a closed claim."""
    from tests.hermes_cli.kanban_records_board import switch

    board = request.getfixturevalue("rig")
    state = bw.BoomerangWakeState()
    running = []
    for slug, tid in (("default", board.tid), ("ops", _named_board("ops"))):
        claim, still = _claim_on(board, slug, tid, 1, row="crash_first_occurrence"), _claim_on(board, slug, tid, 2)
        assert state.claim(claim["key"], claim) and state.claim(still["key"], still)
        report = dict(claim_key=claim["key"], parts=["turn"], turn="undelivered")
        state.update_claim(claim["key"], state="terminal", outcome="retry", handback=(slug, report))
        running.append(still["key"])
    closed = _claim_on(board, "ops", tid, 3)
    assert state.claim(closed["key"], closed)
    state.update_claim(closed["key"], state="terminal", outcome="retry")
    state.path.unlink()
    switch(board.home, owed_wakes="off")
    assert bw.BoomerangWakeState().bump_retry("t_other") == 1
    board.sql("DELETE FROM boomerang_imports")
    switch(board.home, owed_wakes="on")
    for _ in range(2):   # the import, and a start after it
        fresh = bw.BoomerangWakeState()
        assert set(fresh.handbacks()) == {"default", "ops"} and set(running) <= set(fresh.claims())
        assert (fresh.retries("t_other"), fresh.retries(board.tid), fresh.retries(tid)) == (1, 1, 1)


def test_a_dead_letter_is_kept_when_the_archive_has_only_its_closed_claim(request):
    """A dead letter does not hold its claim back from the archive, so after the loss of the mirror and of the import
    mark the files name its event without its text. The report settled in the files before the loss stays settled."""
    from tests.hermes_cli.kanban_records_board import switch

    board = request.getfixturevalue("rig")
    state = bw.BoomerangWakeState()
    slugs = {"default": board.tid, "ops": _named_board("ops")}
    for slug, tid in slugs.items():
        for event, did in ((1, "dead"), (2, "settled")):
            claim = _claim_on(board, slug, tid, event)
            assert state.claim(claim["key"], claim)
            report = dict(claim_key=claim["key"], parts=["turn"], turn=f"full read {slug}")
            state.update_claim(claim["key"], state="terminal", outcome="approve", handback=(f"{slug}-{did}", report))
        state.dead_letter(f"{slug}-dead", dict(state.handbacks()[f"{slug}-dead"], dead_at=1.0), left=[])
    switch(board.home, owed_wakes="off")
    for slug in slugs:
        bw.BoomerangWakeState().drop_handback(f"{slug}-settled")
    state.path.unlink()
    assert bw.BoomerangWakeState().bump_retry("t_other") == 1
    board.sql("DELETE FROM boomerang_imports")
    switch(board.home, owed_wakes="on")
    for _ in range(2):   # the import, and a start after it
        fresh = bw.BoomerangWakeState()
        assert {did: row["turn"] for did, row in fresh.dead_letters().items()} == {
            "default-dead": "full read default", "ops-dead": "full read ops"}
        assert fresh.handbacks() == {}


def test_a_restarted_helpers_report_is_kept_when_the_files_have_only_its_predecessor(request):
    """The archive keeps the helper that a restart cut; its successor's report is only in the rows."""
    from tests.hermes_cli.kanban_records_board import switch

    board = request.getfixturevalue("rig")
    switch(board.home, owed_wakes="off")   # a row has one key: only the files name a successor
    state = bw.BoomerangWakeState()
    for slug, tid in (("default", board.tid), ("ops", _named_board("ops"))):
        cut = _claim_on(board, slug, tid)
        successor = dict(cut, key=cut["key"] + "#restart1", delegation_id=f"{slug}-second")
        assert state.claim(cut["key"], cut) and state.claim(successor["key"], successor)
        state.update_claim(cut["key"], state="terminal", outcome="redispatched_after_restart",
                           redispatched_as=successor["key"])
    switch(board.home, owed_wakes="on")
    state = bw.BoomerangWakeState()
    for key in list(state.claims()):
        report = dict(claim_key=key, parts=["turn"], turn="undelivered")
        state.update_claim(key, state="terminal", outcome="retry", handback=(key.split("|")[0], report))
    assert set(state.handbacks()) == {"default", "ops"}
    state.path.unlink()
    switch(board.home, owed_wakes="off")
    bw.BoomerangWakeState().bump_retry("t_other")
    board.sql("DELETE FROM boomerang_imports")
    switch(board.home, owed_wakes="on")
    for _ in range(2):   # the import, and a start after it
        assert set(bw.BoomerangWakeState().handbacks()) == {"default", "ops"}


def test_a_failed_claim_on_a_named_board_spends_no_retry(request):
    """An older counter of the card is on ``default``: what a claim spends is still written with the claim."""
    import pytest
    import sqlite3
    from tests.hermes_cli.kanban_records_board import switch
    from hermes_cli import kanban_db_connect as db

    board = request.getfixturevalue("rig")
    tid = _named_board("ops")

    def on_ops(sql):
        with db.connect_closing(board="ops") as conn:
            conn.execute(sql)
            conn.commit()

    def spent():
        state = bw.BoomerangWakeState()
        return state.retries(tid), state.restart_spent(tid)

    def claim_fails_then_lands(claim, before, after):
        for event in ("INSERT", "UPDATE"):
            on_ops(f"CREATE TRIGGER no_{event} BEFORE {event} ON owed_wakes BEGIN SELECT RAISE(ABORT, 'refused'); END")
        with pytest.raises(sqlite3.Error, match="refused"):
            bw.BoomerangWakeState().claim(claim["key"], dict(claim))
        assert spent() == before
        for event in ("INSERT", "UPDATE"):
            on_ops(f"DROP TRIGGER no_{event}")
        assert bw.BoomerangWakeState().claim(claim["key"], dict(claim))
        assert spent() == after

    switch(board.home, owed_wakes="off")
    assert bw.BoomerangWakeState().bump_restart_retry(tid) == 1   # its claim was pruned
    switch(board.home, owed_wakes="on")
    assert spent() == (0, 1)
    first = _claim_on(board, "ops", tid, row="crash_first_occurrence")
    claim_fails_then_lands(first, (0, 1), (1, 1))
    again = dict(first, restart_redispatch=True, _replaces=first["delegation_id"], delegation_id="second")
    claim_fails_then_lands(again, (1, 1), (1, 2))
    assert bw.BoomerangWakeState().reset_counters(tid) and spent() == (0, 0)


def _retire_report(board, slug, tid, did="kept"):
    """An undelivered report whose card is then deleted."""
    from hermes_cli import kanban_db as kb, kanban_db_connect as db

    state = bw.BoomerangWakeState()
    claim = _claim_on(board, slug, tid, 9)
    assert state.claim(claim["key"], claim)
    state.update_claim(claim["key"], state="terminal",
                       handback=(did, dict(claim_key=claim["key"], parts=["turn"], turn="undelivered")))
    with db.connect_closing(board=slug) as conn:
        assert kb.delete_task(conn, tid)


def test_retired_reports_do_not_use_up_the_dead_letter_cap(request, monkeypatch):
    from hermes_cli import kanban_db as kb, kanban_db_connect as db

    board = request.getfixturevalue("rig")
    monkeypatch.setattr(bw, "DEAD_LETTER_KEEP", 2)
    with db.connect_closing() as conn:
        gone = kb.create_task(conn, title="gone", assignee="worker")
    _retire_report(board, "default", gone)   # newer than every ordinary one below
    for n in (1, 2, 3):
        live = entry(board, n)
        assert bw.BoomerangWakeState().claim(live["key"], live)
        bw.BoomerangWakeState().dead_letter(f"live-{n}", dict(claim_key=live["key"], parts=["turn"], turn="t",
                                                              task_id=board.tid, dead_at=float(n)), left=[])
        assert set(bw.BoomerangWakeState().dead_letters()) == {"kept", *(f"live-{i}" for i in range(max(1, n - 1), n + 1))}


def test_reimport_keeps_a_board_that_holds_only_retired_reports(request):
    from tests.hermes_cli.kanban_records_board import switch

    board = request.getfixturevalue("rig")
    _retire_report(board, "ops", _named_board("ops"))
    assert set(bw.BoomerangWakeState().dead_letters()) == {"kept"}
    bw.state_path().unlink()   # only the board has the report
    switch(board.home, owed_wakes="off")
    here = entry(board)
    assert bw.BoomerangWakeState().claim(here["key"], here)
    switch(board.home, owed_wakes="on")
    for _ in range(2):
        state = bw.BoomerangWakeState()
        assert set(state.claims()) == {here["key"]} and set(state.dead_letters()) == {"kept"}


def test_a_stale_file_does_not_replace_the_owner_checkpoint(request, monkeypatch):
    from gateway import kanban_owner_wake as owner
    from tests.hermes_cli.kanban_records_board import switch

    board = request.getfixturevalue("rig")
    switch(board.home, owed_wakes="off")
    state = owner.runner_state(board.runner())
    state.cursors["default"] = 42
    state.write_owner_wake_state(10)
    switch(board.home, owed_wakes="on")
    state = owner.runner_state(board.runner())
    state.prepare_checkpoint("default")
    state.cursors["default"], state.pending["held"] = 50, _held_card("held", 50)

    def full(*args):
        raise OSError("no space")
    with monkeypatch.context() as m:
        m.setattr(owner.os, "replace", full)
        state.write_owner_wake_state(11)
    for _ in range(2):   # a restart writes nothing, so the second one finds the same stale file
        state = owner.runner_state(board.runner())
        assert state.cursors == {"default": 42}
        state.prepare_checkpoint("default")
        assert state.cursors == {"default": 50} and "held" in state.pending
    # A gateway with the switch off that did go on from that file owns the position again.
    switch(board.home, owed_wakes="off")
    state = owner.runner_state(board.runner())
    state.cursors["default"] = 45
    state.write_owner_wake_state(12)
    switch(board.home, owed_wakes="on")
    state = owner.runner_state(board.runner())
    state.prepare_checkpoint("default")
    assert state.cursors == {"default": 45} and not state.pending


def test_reimport_does_not_revive_a_retired_report(request):
    from tests.hermes_cli.kanban_records_board import switch

    board = request.getfixturevalue("rig")
    _retire_report(board, "ops", _named_board("ops"))   # the file still has it as a handback to send
    switch(board.home, owed_wakes="off")
    here = entry(board)
    assert bw.BoomerangWakeState().claim(here["key"], here)
    switch(board.home, owed_wakes="on")
    for _ in range(2):
        state = bw.BoomerangWakeState()
        assert not state.handbacks()
        assert set(state.claims()) == {here["key"]} and set(state.dead_letters()) == {"kept"}


def test_control_goes_by_the_mode_of_the_boards_home(request, monkeypatch):
    import asyncio
    from gateway.kanban_home_link import home_link
    from tests.hermes_cli.kanban_records_board import switch
    from hermes_cli import kanban_coordinator

    board = request.getfixturevalue("rig")
    switch(board.home, owed_wakes="off")
    runner = board.runner()
    pointer = kanban_coordinator.Pointer("away", home="the-home")
    monkeypatch.setattr(kanban_coordinator, "away", lambda: pointer)
    home_link(runner).said_mode(pointer, "on")
    params = dict(platform="telegram", chat_id="missing", chat_type="group", text="hello", user_id="member")
    answer = asyncio.run(runner._deliver_control_wake(params))
    assert not answer["delivered"] and "no live conversation" in answer["error"], answer
    assert not board.adapter.handled


def test_a_given_up_line_leaves_the_failed_helpers_wake_to_the_owner(request, monkeypatch):
    """The chat takes no line any more. The wake of a helper that never started is still the owner's."""
    import asyncio
    import pytest
    from gateway import kanban_owner_wake as owner
    from gateway.kanban_watchers_notifier import MAX_SEND_FAILURES
    from tests.gateway.test_kanban_owed_wake_restart import block
    from tests.gateway.test_kanban_owed_wakes_switch import gateway, tick

    board = request.getfixturevalue("rig")
    block(board)
    board.sql("UPDATE tasks SET boomerang_wake=1")
    runner = gateway(board)
    monkeypatch.setattr(bw, "post_logs", lambda text: None)
    monkeypatch.setattr(bw, "_INFLIGHT", {})

    def no_task(*_args):
        raise RuntimeError("no helper task")

    async def refused(*_args, **_kwargs):
        raise RuntimeError("chat refuses the line")

    row = "SELECT state, holder, outcome FROM owed_wakes"
    with monkeypatch.context() as m:
        m.setattr(queue, "run_queued", no_task)
        with pytest.raises(RuntimeError, match="no helper task"):
            asyncio.run(owner.tick(runner, use_default_pr_health=False))
        m.setattr(owner, "resolve_settings", lambda: (False, ()))
        assert board.sql(row) == [("handled", "boomerang", "dispatch_failed")]
        m.setattr(board.adapter, "send", refused)
        for _ in range(MAX_SEND_FAILURES):
            assert board.sql("SELECT count(*) FROM kanban_notify_subs") == [(1,)]
            tick(board, m, runner)
        assert board.sql("SELECT count(*) FROM kanban_notify_subs") == [(0,)]   # given up
    assert board.sql(row) == [("handled", "boomerang", "dispatch_failed")] and not board.adapter.handled
    assert asyncio.run(owner.tick(runner, use_default_pr_health=False)) == 1
    assert len(board.adapter.handled) == 1 and board.states() == [("delivered",)]


def test_a_locked_read_of_the_checkpoint_keeps_the_scan_position(request, monkeypatch):
    """The event is older than the lookback of a first scan: only the saved position still finds it."""
    import sqlite3
    from gateway import kanban_owner_wake as owner
    from tests.gateway.test_kanban_owed_wake_restart import block, scan
    from hermes_cli import kanban_db as kb

    board = request.getfixturevalue("rig")
    block(board)
    board.sql("UPDATE task_events SET created_at=created_at-3600")
    state = owner.runner_state(board.runner())
    state.prepare_checkpoint("default")
    state.cursors["default"] = 0
    state.write_owner_wake_state(10)
    state.path.unlink()
    runner = board.runner()
    holder = sqlite3.connect(kb.kanban_db_path("default"), isolation_level=None)
    with monkeypatch.context() as m:
        m.setenv("HERMES_KANBAN_BUSY_TIMEOUT_MS", "50")
        holder.execute("BEGIN IMMEDIATE")
        try:
            assert scan(board, runner) == 0
        finally:
            holder.execute("ROLLBACK")
            holder.close()
    assert not state.path.exists()
    assert scan(board, runner) == 1


def test_a_failed_read_does_not_let_a_stale_file_replace_the_checkpoint(request, monkeypatch):
    import sqlite3
    from gateway import kanban_owner_wake as owner
    from hermes_cli import kanban_wakes

    board = request.getfixturevalue("rig")
    state = owner.runner_state(board.runner())
    state.prepare_checkpoint("default")
    state.cursors["default"] = 42
    state.write_owner_wake_state(10)
    state.cursors["default"], state.pending["held"] = 50, _held_card("held", 50)

    def full(*args):
        raise OSError("no space")

    def locked(*args, **kwargs):
        raise sqlite3.OperationalError("database is locked")
    with monkeypatch.context() as m:
        m.setattr(owner.os, "replace", full)
        state.write_owner_wake_state(11)
    state = owner.runner_state(board.runner())
    with monkeypatch.context() as m:
        m.setattr(kanban_wakes, "local_owner_checkpoint", locked)
        state.prepare_checkpoint("default")
        state.comment_floor["default"] = 2
        state.write_owner_wake_state(12)
    state.prepare_checkpoint("default")
    assert state.cursors == {"default": 50} and "held" in state.pending


def test_a_card_with_a_report_is_deleted_without_unixepoch(request):
    """SQLite before 3.38 has no such function."""
    import sqlite3
    from hermes_cli import kanban_db as kb, kanban_db_connect as db

    board = request.getfixturevalue("rig")
    state, claim = bw.BoomerangWakeState(), entry(board)
    assert state.claim(claim["key"], claim)
    report = dict(claim_key=claim["key"], parts=["turn"], turn="undelivered")
    state.update_claim(claim["key"], state="terminal", handback=("report", report))

    def absent():
        raise sqlite3.OperationalError("no such function: unixepoch")
    with db.connect_closing() as conn:
        conn.create_function("unixepoch", 0, absent)
        assert kb.delete_task(conn, board.tid)
        removed, = conn.execute("SELECT json_extract(detail, '$.removed_at') FROM retired_reports").fetchone()
    assert isinstance(removed, int)
