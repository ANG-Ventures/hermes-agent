"""What has to hold before ``records.card_homes`` is set to ``on``: one answer about whose card it is, no lost wake."""
import asyncio
import json
import shutil
from pathlib import Path

import pytest

from gateway import kanban_owner_wake as ow
from gateway import kanban_watchers as watchers
from gateway.config import Platform
from gateway.session import SessionSource
from gateway.session_context import clear_session_vars, scoped_session_key, set_session_vars
from tests.gateway.test_conversation_writer import _discord, _open, _settled
from tests.gateway.test_kanban_owner_wake import _card, _comment, _comment_state, _parked, env as wake_env
from tests.hermes_cli import kanban_records_board as rec
from tests.hermes_cli.test_kanban_card_home_columns import card, chat, home, home_of, key, stored
from tests.hermes_cli.test_kanban_coordinator import _board_on_b_stale_copy_on_a, hosts
from hermes_cli import conversations, kanban, kanban_coordinator, kanban_db as kb, kanban_home_index as index
from hermes_constants import get_hermes_home

__all__ = ["home", "hosts", "wake_env"]   # fixtures

C1, C2 = "111111111111111111", "222222222222222222"


def _tool(name: str, session: str, route: str, **args) -> dict:
    """An agent's tool call in a gateway turn of the chat *route*."""
    from tools import kanban_tools  # noqa: F401 -- registers the toolset
    from tools.registry import registry

    tokens = set_session_vars(platform="discord", chat_id=route.rsplit(":", 1)[1], session_key=route,
                              session_id=session, profile="default")
    try:
        return json.loads(registry.dispatch(name, {"board": "default", **args}))
    finally:
        clear_session_vars(tokens)


def _refused(tid: str, session: str, route: str, board: str = "default") -> bool:
    with kb.connect_closing(board=board) as conn, scoped_session_key(route), \
            kb.mutation_actor(session_ids=[session], profile="reader"):
        try:
            kb.check_home_session(conn, tid, "block")
        except kb.ForeignSessionMutationError:
            return True
    return False


# --- the needs-input page ---------------------------------------------------------------------------------------

def test_a_page_found_by_the_session_goes_out_through_that_sessions_bot(home, monkeypatch):
    source = SessionSource(platform=Platform.DISCORD, chat_id=C1, chat_type="group", user_id="U1")
    rec.switch(home, conversations="on", card_homes="off")
    conversations.upsert(source, profile="ops", session_id="s1", session_key=f"agent:ops:discord:group:{C1}")
    sent = []
    monkeypatch.setattr(watchers, "_alert_notify_script", lambda: "unused")
    monkeypatch.setattr(watchers, "_notify_send",
                        lambda script, msg, args, **kw: sent.append((args, kw["profile"])) or True)
    with kb.connect_closing() as conn:
        tid = card(conn, "s1", priority=150)
        assert kb.block_task(conn, tid, reason="which option?", kind="needs_input")
        assert home_of(conn, tid) == (None, None, None)
        rec.switch(home, conversations="on", card_homes="on")
        item, = kb.needs_input_page_candidates(conn)
    assert watchers._send_needs_input_page("default", item)
    assert sent == [(["--target", C1], "ops")]


# --- the owner wake ----------------------------------------------------------------------------------------------

@pytest.mark.parametrize("stale", ["previous", "released"])
def test_a_wake_waits_for_the_store_to_learn_the_chats_new_session(wake_env, stale):
    rec.switch(get_hermes_home(), conversations="on", card_homes="on")
    owner = wake_env["owner"]

    def runs(session: str) -> None:
        conversations.upsert(owner.origin, profile="default", session_key=owner.session_key, session_id=session)

    runs("previous")
    tid = _card(wake_env, session="previous")
    if stale == "released":
        conversations.release(owner.session_key, profile="default", session_id="previous")
    _parked(tid)
    _comment(wake_env, tid, "a ruling")
    state = _comment_state(wake_env)
    late = 1000.0 + 2 * ow.PENDING_MAX_AGE_SECONDS
    for now in (1000.0, 1005.0, late):
        assert asyncio.run(ow.tick(wake_env["runner"], now=now, state=state)) == 0
        assert state.pending, "the chat runs a session the store has not seen yet: still owed"
    runs(owner.session_id)
    assert asyncio.run(ow.tick(wake_env["runner"], now=late + 5, state=state)) == 1
    assert not state.pending


def test_a_wake_of_a_chat_that_is_gone_is_not_kept(wake_env):
    rec.switch(get_hermes_home(), conversations="on", card_homes="on")
    chat("gone", "previous")
    conversations.release(key("gone"), profile="default", session_id="previous")
    tid = _card(wake_env, session="previous")
    _parked(tid)
    _comment(wake_env, tid, "a ruling")
    state = _comment_state(wake_env)
    assert asyncio.run(ow.tick(wake_env["runner"], now=1000.0, state=state)) == 0
    assert not state.pending


# --- two chats that run one session --------------------------------------------------------------------------------

def test_a_card_belongs_to_the_chat_that_made_it_not_to_the_one_that_resumed_its_session(home):
    rec.switch(home, conversations="on", card_homes="on")
    store = _open(home)
    first, second = (store.get_or_create_session(_discord(c)) for c in (C1, C2))
    _settled(store)
    session = first.session_id
    second = store.switch_session(second.session_key, session)
    _settled(store)
    for route, other, titles in ((first.session_key, second.session_key, ("buy paint", "call the plumber")),
                                 (second.session_key, first.session_key, ("water plants", "renew passport"))):
        parent, child = (_tool("kanban_create", session, route, title=title, assignee="human:ace")["task_id"]
                         for title in titles)
        with kb.connect_closing() as conn:
            recorded = conversations.get(home_of(conn, child)[1])
        assert recorded.session_key == route
        assert "error" not in _tool("kanban_link", session, route, parent_id=parent, child_id=child)
        assert _refused(child, session, other)


def test_a_card_made_for_another_session_goes_by_that_session(home):
    rec.switch(home, conversations="on", card_homes="on")
    chat("A", "shared")
    chat("A", "a-now")
    b = chat("B", "shared")
    with kb.connect_closing() as conn, scoped_session_key(key("A")), \
            kb.mutation_actor(session_ids=["a-now"], profile="reader"):
        assert home_of(conn, card(conn, "shared"))[1] == b


# --- the lists give the guard's answer ---------------------------------------------------------------------------

@pytest.mark.parametrize("scenario", ["new", "resumed"])
def test_the_lists_an_agent_reads_agree_with_the_guard(home, monkeypatch, scenario):
    rec.switch(home, conversations="on", card_homes="on")
    stored("old", session_key=key(C1), chat_id=C1)
    chat(C1, "old")
    with kb.connect_closing() as conn:
        tid = card(conn, "old", title="made in C1")
    chat(C1, "new")
    session, route = ("new", key(C1))
    if scenario == "resumed":
        chat(C2, "old")
        session, route = "old", key(C2)
    mine = scenario == "new"
    assert _refused(tid, session, route) is not mine
    listed = _tool("kanban_list", session, route)
    assert ([t["id"] for t in listed["tasks"]], [t["id"] for t in listed["other_sessions"]]) == (
        ([tid], []) if mine else ([], [tid]))
    monkeypatch.setenv("HERMES_SESSION_ID", session)
    monkeypatch.setenv("HERMES_SESSION_KEY", route)
    own, _, others = kanban.run_slash("--board default list").partition("OTHER SESSIONS")
    assert (tid in own, tid in others) == (mine, not mine)


def test_other_boards_leaves_out_a_card_of_a_chat_that_resumed_an_ancestor(home, monkeypatch):
    from persistence.conversation.sessions import NewSession
    from persistence_assembly import open_persistence, profile_scope

    rec.switch(home, conversations="on", card_homes="on")
    with open_persistence(profile_scope()) as store:
        store.sessions.create(NewSession(session_id="a1", source="discord", session_key=key(C1)))
        store.sessions.create(NewSession(session_id="a2", source="discord", session_key=key(C1), parent_session_id="a1"))
    kb.create_board("second")
    chat(C1, "a1")
    with kb.connect_closing(board="second") as conn:
        mine = card(conn, "a1", title="mine")
        chat(C1, "a2")
        chat(C2, "a1")
        foreign = card(conn, "a1", title="foreign")
    index.resync()
    kb.clear_home_ids_cache()
    monkeypatch.setenv("HERMES_SESSION_ID", "a2")
    monkeypatch.setenv("HERMES_SESSION_KEY", key(C1))
    out = kanban.run_slash("--board default list --home")
    assert "OTHER BOARDS (1 open home card)" in out and mine in out and foreign not in out
    assert not _refused(mine, "a2", key(C1), "second") and _refused(foreign, "a2", key(C1), "second")


# --- a board on another computer than the gateway ------------------------------------------------------------------

@pytest.mark.platforms("posix")
@pytest.mark.parametrize("store_on_b", ["none", "old copy"])
def test_a_forwarded_call_names_the_chat_by_the_gateways_own_store(hosts, store_on_b):
    a, _ = _board_on_b_stale_copy_on_a(hosts)
    b = hosts("b")
    for root in (b, a):
        rec.switch(root, conversations="on", card_homes="on")
    hosts("a")

    def say(name: str, session: str, text: str) -> str:
        with scoped_session_key(key(name)):
            return kanban_coordinator.run_slash(f"--board default {text}", session_id=session)

    cid = chat("A", "s-old")
    chat("B", "s-b")
    if store_on_b == "old copy":
        (b / "gateway").mkdir(exist_ok=True)
        for file in (a / "gateway").glob("conversations.db*"):
            shutil.copy(file, b / "gateway")
    tid = say("A", "s-old", "create 'made in A' --assignee human:ace").split()[1]
    chat("A", "s-new")      # an unlinked /new, known to the gateway's store only
    assert tid in say("A", "s-new", "list --home --json")
    assert tid not in say("B", "s-b", "list --home --json")
    assert tid in {t["id"] for t in _tool("kanban_list", "s-new", key("A"))["tasks"]}
    assert tid not in {t["id"] for t in _tool("kanban_list", "s-b", key("B"))["tasks"]}
    assert "refused" in say("B", "s-b", f"archive {tid}")
    assert "refused" not in say("A", "s-new", f"archive {tid}")
    hosts("b")
    with kb.connect_closing() as conn:
        assert home_of(conn, tid)[1] == cid


# --- the home index ----------------------------------------------------------------------------------------------

def test_a_board_without_the_home_columns_is_named_and_does_not_stop_the_index(home, capsys):
    rec.switch(home, conversations="off", card_homes="off")
    kb.create_board("older")
    with kb.connect_closing() as conn:
        here = card(conn, "s1")
    with kb.connect_closing(board="older") as conn:
        there = card(conn, "s1")
    rec.make_legacy(Path(kb.kanban_db_path(board="older")))
    assert kanban.kanban_command(kanban._slash_parser()[0].parse_args(["home-index"])) == 0
    out = capsys.readouterr().out
    assert "errors=0" in out and "no home columns yet: older" in out and "default" not in out.partition("no home")[2]
    assert {c["id"] for c in index.open_cards(["s1"])} == {here, there}
    report = index.resync(check_only=True)
    assert (report["drift"], report["unmigrated"]) == (0, ["older"])
