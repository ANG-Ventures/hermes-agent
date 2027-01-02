"""Card-event helpers of a gateway whose board is on another computer (t_bef1b677).

Two kanban homes stand in for two computers, as in ``tests/hermes_cli/test_kanban_coordinator.py``: ``ssh`` on PATH runs the
far command under the other home in a child process. The helper itself is the test's: it runs real ``hermes kanban``
commands from the environment a helper's shell gets, and answers with a verdict.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent.delegation_context import KANBAN_HELPER_DOOR_ENV, delegated_child_context
from gateway import kanban_boomerang_wake as ah
from gateway import kanban_home_route as hr
from gateway import kanban_owner_wake as ow
from gateway import kanban_owner_wake_away as away
from gateway import kanban_wake_pool as pool
from gateway.config import GatewayConfig, Platform
from gateway.run import GatewayRunner
from gateway.runtime_ownership import ProfileOwnership
from gateway.session import SessionSource, SessionStore
from hermes_cli import conversations
from hermes_cli import kanban_board_home as board_home
from hermes_cli import kanban_coordinator as kco
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_notify as kbn
from hermes_cli import kanban_helper_door as door_of
from hermes_cli.kanban import _slash_parser
from hermes_constants import get_hermes_home, reset_hermes_home_override, set_hermes_home_override
from terminal_backends.local import build_subprocess_env
from tests.gateway.test_kanban_wake_defer import RecordingAdapter, _tick
from tests.hermes_cli import kanban_records_board as rec
from tests.hermes_cli import test_kanban_coordinator as _two

pytestmark = [pytest.mark.platforms("posix"), pytest.mark.slow_test(
    240, reason="each board step of a helper is a call answered by the other home in a child process")]
hosts = _two.hosts
TRAIN = {"by": "card-mechanical-wake", "source": "main-train", "episode": "main-train-owner:o/r#1:a:b", "text": "main is red"}


@pytest.fixture
def rig(hosts, tmp_path, monkeypatch):
    """A gateway on a with a chat; ``rig.board_on("b")`` puts the board, with two cards and the chat's subscription, there.
    b runs a gateway too (the dispatcher is in it), so its ``gateway.lock`` is held all the time."""
    there = ProfileOwnership()
    for name in ("b", "a"):
        rec.switch(hosts(name), owed_wakes="on")
    a = hosts("a")
    monkeypatch.setattr(conversations, "conversations_db_path", lambda: a / "chats.db")
    store = SessionStore(a / "sessions", GatewayConfig())
    source = SessionSource(Platform.DISCORD, "chat-1", chat_type="group", user_id="member")
    chat = store.get_or_create_session(source)
    cid = conversations.upsert(source, profile="default", session_key=chat.session_key, session_id=chat.session_id)
    adapter, children = RecordingAdapter(), []
    monkeypatch.setattr(ah, "_INFLIGHT", {})
    monkeypatch.setattr(ah, "post_logs", lambda _text: None)
    monkeypatch.setattr(ow, "default_pr_health", lambda: None)
    rows = {chat.session_id: {"session_key": chat.session_key, "profile_name": "default", "origin_json": json.dumps(
        {"platform": "discord", "chat_id": "chat-1", "chat_type": "group", "user_id": "member"})}}
    monkeypatch.setattr(hr, "read_session_row", rows.get)

    async def parent(*_a, **_k):
        return SimpleNamespace(model="m", provider="p", session_id=chat.session_id), ah.MODE_FRESH
    monkeypatch.setattr(ah, "parent_resolver", parent)
    monkeypatch.setattr("agent.agent_runtime_helpers._pre_tool_block_message", lambda *_a, **_k: (None, None))
    r = SimpleNamespace(a=a, cid=cid, hosts=hosts, adapter=adapter, children=children, work=lambda run: None, mp=monkeypatch,
                        verdict={"action": "acknowledge", "evidence": ["a -> b"], "summary": "read: a flake, nothing to do"})

    def delegate(goal, **_kw):
        """The child: its commands run as a helper's do, then it answers."""
        def hermes(*argv, stdin=None):
            return subprocess.run([sys.executable, "-m", "hermes_cli.main", "kanban", *argv], capture_output=True, text=True,
                                  input=stdin, stdin=None if stdin else subprocess.DEVNULL,
                                  check=False,        # the far side of the stand-in for ssh has this environment too: it needs the path
                                  env={**build_subprocess_env(), "PYTHONPATH": str(Path(ah.__file__).parents[1])})
        ah.BoomerangWakeState(a / "gateway" / ah.STATE_FILENAME).update_claim(ah._WAKE_ENTRY.get()["key"], child_session="child-1")   # as its watcher notes it
        with delegated_child_context("child-1"):
            r.work(hermes)
        children.append(goal)
        nonce = goal.split("verdict_nonce: ")[1].split()[0]
        return json.dumps({"results": [{"status": "completed", "summary":
            f"<<<BOOMERANG-VERDICT nonce={nonce}>>>\n{json.dumps(r.verdict)}\n<<<END-VERDICT>>>"}]})
    monkeypatch.setattr("agent.subagents.spawn.delegate_task", delegate)

    def board_on(name, kind="mechanical_wake", payload=TRAIN, subscribed=True):
        r.board = hosts(name)
        with kbc.connect_closing() as conn:
            r.card, r.other = (kb.create_task(conn, title=t, assignee="alpha", session_id=chat.session_id,
                                              boomerang_wake=True) for t in ("the card", "another card"))
            conn.execute("UPDATE tasks SET home_conversation_id = ?", (cid,))
            if subscribed:
                kbn.add_notify_sub(conn, task_id=r.card, platform="discord", chat_id="chat-1", chat_type="group",
                                   user_id="member", notifier_profile="default", delivery_mode="notify+wake")
                conn.execute("UPDATE kanban_notify_subs SET conversation_id = ?, last_event_id = "
                             "(SELECT MAX(id) FROM task_events)", (cid,))
            with kb.write_txn(conn):
                kb._append_event(conn, r.card, kind, payload)
            r.event = conn.execute("SELECT MAX(id) FROM task_events").fetchone()[0]
        hosts("a")
        if name != "a":
            kbc.connect().close()       # the copy the board left here: it has none of these cards
            kco.write_pointer(a, kco.Pointer(kco.AWAY, "b-host", name, _two.REMOTE_CMD, 1))
            kco.write_pointer(r.board, kco.Pointer(epoch=1, origin="a-host"))
            there.reserve([r.board])
    r.board_on = board_on

    def tick():
        runner = GatewayRunner.__new__(GatewayRunner)
        runner._running, runner.adapters = True, {Platform.DISCORD: adapter}
        runner._kanban_sub_fail_counts, runner._kanban_dispatcher_lock_handle = {}, object()
        runner.session_store = store
        runner._active_profile_name = lambda: "default"
        runner._adapter_for_source = lambda _source: adapter

        async def go():
            with monkeypatch.context() as m:
                await _tick(m, runner)
            await asyncio.gather(*ah._INFLIGHT.values())
        asyncio.run(go())
    r.tick = tick

    def comments(card):
        root = a if r.board == a else hosts("b")
        with kbc.connect_closing(root / "kanban.db", readonly=True) as conn:
            said = [(c.author, c.body) for c in kb.list_comments(conn, card)]
        hosts("a")
        return said
    r.comments = comments
    yield r
    for home in there.homes:
        there.release(home)


def _open_claims(home):
    """What a gateway of ``home`` takes for its own: it starts again the helpers of those it has no thread for."""
    code = ("import json; from gateway import kanban_boomerang_wake as ah; from gateway.runtime_ownership import process_ownership\n"
            "process_ownership.owns = lambda _home: True\n"       # the test holds the lock of b
            "print(json.dumps([c['task_id'] for c in ah.BoomerangWakeState().claims().values()]))")
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False, env={
        **os.environ, "PYTHONPATH": str(Path(ah.__file__).parents[1]), "HERMES_HOME": str(home), "HERMES_KANBAN_HOME": str(home)})
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout.splitlines()[-1])


def _reads_and_writes(rig, out):
    def work(hermes):
        out["show"] = hermes("show", rig.card)
        out["comment"] = hermes("comment", rig.card, "the helper was here")
        out["piped"] = hermes("comment", rig.card, "--body-file", "-", stdin="and from a pipe")
        out["other"] = hermes("comment", rig.other, "not my card")
        out["other read"] = hermes("show", rig.other)
        out["verb"] = hermes("complete", rig.card, "--summary", "done by a helper")
        out["operator"] = hermes("comment", rig.card, "granted", "--grant", "g-1")
        out["env"] = build_subprocess_env()
        out["claims"] = [_open_claims(home) for home in (rig.a, rig.board)]
    rig.work = work


@pytest.mark.parametrize("home", ["b", "a"])
def test_a_main_train_event_is_read_by_a_helper_and_its_comment_is_on_the_card(rig, home):
    """``a``: the board on the gateway's computer, where nothing of the door exists. The outcome is the same."""
    out = {}
    _reads_and_writes(rig, out)
    rig.board_on(home)
    if home == "b":         # the live setting; a pool helper needs the dispatcher's list of ready hosts, which is not here
        rig.mp.setattr(pool, "_settings", lambda: (frozenset({"main_train"}), "alpha"))
    asked = []
    at_home = kco.at_home
    rig.mp.setattr(kco, "at_home", lambda reader, *a, **kw: asked.append(reader) or at_home(reader, *a, **kw))
    rig.tick()
    assert len(rig.children) == 1 and rig.adapter.handled == []         # a helper read it, no turn in the chat
    assert out["show"].returncode == 0 and "the card" in out["show"].stdout, out["show"].stderr
    assert out["comment"].returncode == out["piped"].returncode == 0, out["comment"].stderr + out["piped"].stderr
    said = rig.comments(rig.card)
    assert [body for author, body in said if author.endswith("(subagent)")] == ["the helper was here", "and from a pipe"]
    assert [author for author, body in said if body.startswith("[boomerang-wake] acknowledge: read: a flake")] == [ah.AUTHOR]
    assert out["verb"].returncode != 0
    with kbc.connect_closing(rig.board / "kanban.db", readonly=True) as conn:       # else its own comment is "card moved"
        by = [e[0] for e in conn.execute("SELECT actor_session_id FROM task_events WHERE task_id = ? AND kind = 'commented' "
                                         "ORDER BY id LIMIT 2", (rig.card,))]
    assert by == ["child-1", "child-1"]
    if home == "a":
        assert asked == [] and KANBAN_HELPER_DOOR_ENV not in out["env"]
        return
    assert out["claims"] == [[rig.card], []]        # the gateway of the board's home has the same profile name
    assert out["other"].returncode != 0 and f"for {rig.card} on board default only" in out["other"].stderr
    assert out["other read"].returncode != 0 and out["operator"].returncode != 0
    assert rig.comments(rig.other) == []
    rig.tick()
    assert len(rig.children) == 1 and rig.adapter.handled == []         # once
    state = ah.BoomerangWakeState()     # the home closed the claim; its files are the gateway's
    for delegation in state.handbacks():
        state.drop_handback(delegation)     # as its delivery does
    archive = state.archive_path
    assert [json.loads(line)["outcome"] for line in archive.read_text().splitlines()] == ["acknowledge"]
    assert not [f for f in (rig.board / "gateway").glob("*wake*.json*") if rig.card in f.read_text()]   # its own gateway's


@pytest.mark.parametrize("path", ["notifier", "owner-wake"])
def test_a_helpers_answer_changes_the_card_on_either_wake_path(rig, path):
    """A card its chat subscribed to, by the notifier; one nobody did, by the owner-wake scan the home runs for the
    gateway. The executor unblocks the card where the board is."""
    rig.verdict = {"action": "retry", "evidence": ["the host answers"], "summary": "the host is back",
                   "block_resolution": {"resolved": True, "authority": "existing", "check": "ssh host true: rc 0"}}
    rig.mp.setattr(ow, "resolve_settings", lambda: (True, ("default",)))
    rig.board_on("b", "blocked", {"kind": "transient", "reason": "the host did not answer"},
                 subscribed=path == "notifier")
    rig.hosts("b")
    ah.stop_file_path().parent.mkdir(exist_ok=True)
    ah.stop_file_path().touch()         # the home's own gateway starts no helpers; the one that asks does
    with kbc.connect_closing() as conn:
        conn.execute("UPDATE tasks SET status = 'blocked', block_kind = 'transient' WHERE id = ?", (rig.card,))
    rig.hosts("a")
    state = ow.WakeState(ow.state_path())
    state.cursors, state.comment_floor = {"default": rig.event - 1}, {"default": rig.event - 1}
    state.write_owner_wake_state(0)
    rig.tick()
    claims = ah.BoomerangWakeState().claims()
    assert [(c["task_id"], c["row"], c["path"], c["outcome"]) for c in claims.values()] == [
        (rig.card, "blocked_assess", path, "retry")]
    assert len(rig.children) == 1 and rig.adapter.handled == []
    rig.hosts("b")
    with kbc.connect_closing() as conn:
        assert kb.get_task(conn, rig.card).status in ("ready", "todo") and kb.get_task(conn, rig.other).status == "ready"


def test_the_answer_goes_to_the_claim_when_the_chat_is_another_profiles(rig):
    """A helper runs in the profile of its card's chat, and its claim is the gateway's."""
    @contextlib.asynccontextmanager
    async def ops(_runner, _source):
        token = set_hermes_home_override(rig.a / "profiles" / "ops")
        try:
            yield
        finally:
            reset_hermes_home_override(token)
    (rig.a / "profiles" / "ops").mkdir(parents=True)
    rig.mp.setattr(GatewayRunner, "_async_profile_scope_for_source", ops)
    homes = []
    rig.work = lambda _hermes: homes.append(get_hermes_home().name)
    rig.board_on("b")
    rig.tick()
    assert homes == ["ops"] and rig.adapter.handled == []
    assert [c["outcome"] for c in ah.BoomerangWakeState().claims().values()] == ["acknowledge"]
    assert [author for author, _ in rig.comments(rig.card)] == [ah.AUTHOR]


@pytest.mark.parametrize("who", ["another chat", "its own chat"])
def test_a_comment_is_judged_by_the_chats_of_the_gateway(rig, who):
    """With helpers on, too: the home has no conversation store, so it names both chats and the gateway compares."""
    for name in ("b", "a"):
        rec.switch(rig.hosts(name), owed_wakes="on", card_homes="on")
    rig.mp.setattr(ow, "resolve_settings", lambda: (True, ("default",)))
    author = rig.cid if who == "its own chat" else "conv-of-another-chat"
    rig.board_on("b", "commented", {"status": "blocked", "author": "ace", "actor_conversation_id": author},
                 subscribed=False)
    with kbc.connect_closing(rig.board / "kanban.db") as conn:
        conn.execute("UPDATE task_events SET actor_session_id = 'a-session' WHERE id = ?", (rig.event,))
    state = ow.WakeState(ow.state_path())
    state.cursors, state.comment_floor = {"default": rig.event - 1}, {"default": rig.event - 1}
    got = kco.at_home(
        "notify-owner-scan", kco.away(), now=time.time(), state={
            **{name: getattr(state, name) for name in away._SCAN_STATE}, "record": away.RECORD, "within": 60, "assess": True})
    assert got["left_out"] == {} and got["row_failures"] == {}
    items = [i for card in got["pending"].values() for i in card["items"]]
    assert [(i["event_id"], i["home_chat"]) for i in items] == [(rig.event, rig.cid)]
    assert len(ow._from_other_chats(items)) == (1 if who == "another chat" else 0)


@pytest.mark.parametrize("silent", ["every question of a helper", "the grant"])
def test_a_home_that_stops_answering_costs_no_event(rig, silent):
    """What the home said before is delivered to the chat, as without helpers."""
    rig.board_on("b")
    at_home = kco.at_home

    def dead(reader, pointer=None, /, **kw):
        if str(kw.get("op")).endswith(":_mint") if silent == "the grant" else reader in ("notify-facts", "helper-board"):
            raise kco.KanbanBoardAway("no answer")
        return at_home(reader, pointer, **kw)
    rig.mp.setattr(kco, "at_home", dead)
    rig.tick()
    assert rig.children == [] and len(rig.adapter.handled) == 1 and rig.card in rig.adapter.handled[0].text


@pytest.mark.parametrize("off", ["stop file", "home keeps no rows"])
def test_switched_off_every_event_goes_to_the_chat(rig, off):
    rig.board_on("b")
    if off == "stop file":
        ah.stop_file_path().parent.mkdir(exist_ok=True)
        ah.stop_file_path().touch()
    else:
        rec.switch(rig.board, owed_wakes="off")
    rig.tick()
    assert rig.children == [] and len(rig.adapter.handled) == 1


def _door(rig, seconds=60.0, **other):
    from hermes_cli import kanban_helper_door as door
    with door.opened({"board": None, "task_id": rig.card, "event_id": rig.event}, seconds):
        return {**door.carried(), **other}


def _serve(rig, door, *argv):
    """The home's own answer, whatever this side would have let through."""
    done = kco._send(kco.away(), "serve", {"argv": list(argv), "env": {"KANBAN_OPERATOR_TOKEN": "synthetic-token"},
                                           "hand": True, "helper": door}, capture=True)
    return done.returncode, done.stderr


def test_the_home_checks_the_grant_itself(rig):
    rig.board_on("b")
    good = _door(rig)
    assert "for" in _serve(rig, good, "comment", rig.other, "x")[1]
    assert "has no `kanban complete`" in _serve(rig, good, "complete", rig.card)[1]
    assert "only" in _serve(rig, good, "--board", "elsewhere", "comment", rig.card, "x")[1]
    for argv in (("--board", "", "comment"), ("comment", "--board", "")):       # no name: the home's current board
        assert "only" in _serve(rig, good, *argv, rig.card, "x")[1]
    assert "no grant" in _serve(rig, {**good, "grant": "guess"}, "comment", rig.card, "x")[1]
    assert "no grant" in _serve(rig, {**good, "task_id": rig.other}, "comment", rig.other, "x")[1]
    assert "cannot be read" in _serve(rig, good, "comment")[1]
    late = _door(rig, seconds=-1)
    assert "time is over" in _serve(rig, late, "comment", rig.card, "x")[1]
    assert "no grant" in _serve(rig, good, "comment", rig.card, "x")[1]         # a newer one ends the one before it
    assert rig.comments(rig.card) == rig.comments(rig.other) == []
    assert _serve(rig, _door(rig), "comment", rig.card, "x")[0] == 0
    assert [author.endswith("(subagent)") for author, _ in rig.comments(rig.card)] == [True]


def test_the_grant_reaches_every_shell_of_the_helper_and_no_other(rig):
    """A child's turn runs on other threads, each with a copy of the context it was started in."""
    import contextvars
    from concurrent.futures import ThreadPoolExecutor
    from tools.code_execution_env import _scrub_child_env
    from hermes_cli import kanban_helper_door as door

    def shells():
        with delegated_child_context("child-1"):
            return [KANBAN_HELPER_DOOR_ENV in env for env in (build_subprocess_env(), _scrub_child_env({"PATH": "/bin"}))]
    rig.board_on("b")
    with ThreadPoolExecutor(1) as threads, door.opened({"board": None, "task_id": rig.card, "event_id": rig.event}, 60):
        assert threads.submit(contextvars.copy_context().run, shells).result() == [True, True]
        assert KANBAN_HELPER_DOOR_ENV not in build_subprocess_env()         # the gateway's own commands
    assert shells() == [False, False]
    rig.mp.setenv(KANBAN_HELPER_DOOR_ENV, json.dumps(_door(rig)))       # a process a helper started, and its own child
    assert shells() == [False, False]


def test_a_helper_in_the_gateways_process_goes_through_its_door_too(rig):
    """A delegate child is a context of this process before it is a process of its own."""
    rig.board_on("b")
    sent = []
    rig.mp.setattr(sys, "argv", ["hermes", "kanban", "show", rig.card])
    args = _slash_parser()[0].parse_args(["show", rig.card])
    with door_of.opened({"board": None, "task_id": rig.card, "event_id": rig.event}, 60), delegated_child_context("child-1"):
        rig.mp.setattr(kco, "_send",
                       lambda _pointer, _action, payload, **_kw: sent.append(payload) or SimpleNamespace(returncode=0))
        assert kco.kanban_entry(args) == 0
    assert sent[0]["helper"]["task_id"] == rig.card and sent[0]["hand"] is False
    assert "KANBAN_OPERATOR_TOKEN" not in sent[0]["env"]


def test_only_marked_steps_run_on_the_home_and_under_the_askers_switches(tmp_path, monkeypatch):
    for op in ("gateway.kanban_boomerang_wake:ledger_append", "os:system", "hermes_cli.kanban_db:archive_task"):
        with pytest.raises(ValueError, match="not a board step"):
            board_home.run(op, [], {}, {})
    here = tmp_path / "boomerang-x.disabled"
    monkeypatch.setenv("BOOMERANG_STALE_GUARD", "1")
    with board_home.asked_by({"stops": [here.name], "env": {"BOOMERANG_STALE_GUARD": "0", "PATH": "x"}, "rows_off": ["r"]}):
        assert board_home.stopped(here) and ah.row_enabled("r") is False and ah.row_enabled("s") is True
        assert os.environ["BOOMERANG_STALE_GUARD"] == "0" and os.environ["PATH"] != "x"
    assert not board_home.stopped(here) and os.environ["BOOMERANG_STALE_GUARD"] == "1"
