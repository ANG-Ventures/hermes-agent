"""Chat ownership survives /new and a merge, not a resume in another chat."""
import pytest

from gateway import kanban_home_route, kanban_owner_wake
from hermes_cli import conversations, kanban_db as kb, kanban_home_index as index
from tests.gateway.test_conversation_writer import _discord, _open, _settled
from tests.gateway.test_kanban_owner_wake import env as wake_env
from tests.hermes_cli.test_kanban_coordinator import hosts
from tests.hermes_cli.test_kanban_home_lineage import lineage
from tests.hermes_cli import kanban_records_board as rec
from tests.hermes_cli.test_kanban_card_home_columns import card, home, home_of, stored


@pytest.mark.parametrize("scenario", ["new", "merged", "resumed"])
def test_chat_owns_card(home, scenario):
    rec.switch(home, conversations="on", card_homes="on")
    store = _open(home)
    # Seed the previous session without a parent edge to its successor.
    old = "old"
    source = _discord()
    key = store._generate_session_key(source)
    stored(old, session_key=key, chat_id=source.chat_id)
    conversations.upsert(source, profile="default", session_key=key, session_id=old)
    other = store.get_or_create_session(_discord("C2"))
    _settled(store)
    with kb.connect_closing() as conn:
        tid = card(conn, old)
        cid = conversations.of_session(old)
        assert cid and home_of(conn, tid)[:2] == ("conversation", cid)
        fresh = store.get_or_create_session(source, force_new=True)
        _settled(store)
        if scenario == "merged":
            survivor = store.get_or_create_session(_discord("C3"))
            _settled(store)
            assert conversations.merge(cid, conversations.of_session(survivor.session_id))
            fresh = survivor
        if scenario == "resumed":
            other = store.switch_session(other.session_key, old)
            _settled(store)
        assert old not in kb.home_ids(fresh.session_id)
        current = kanban_owner_wake.read_card(kb, "default", tid)
        owner = kanban_owner_wake.resolve_owner(store, old, kanban_home_route.read_session_row,
                                                current["home_conversation_id"])
        assert owner is fresh
        with kb.mutation_actor(session_ids=(fresh.session_id,), profile="reader"):
            assert kb.check_home_session(conn, tid, "block") is None
        with kb.mutation_actor(session_ids=(other.session_id,), profile="reader"):
            with pytest.raises(kb.ForeignSessionMutationError):
                kb.check_home_session(conn, tid, "block")
        assert tid in {t.id for t in kb.list_tasks(conn, session_ids=[fresh.session_id])}
        assert tid not in {t.id for t in kb.list_tasks(conn, session_ids=[other.session_id])}
        from hermes_cli import kanban_board_read, kanban_session_closeout, kanban_work_obligations

        assert kanban_home_route.HomeCache().get("default", tid, old)[1].target.chat_id == fresh.origin.chat_id
        for session, mine in ((fresh.session_id, True), (other.session_id, False)):
            assert kanban_work_obligations.is_home_session(conn, tid, session) is mine
            cards, _ = kanban_board_read.board_tasks(
                conn, equals={}, include_archived=False, q="", home="this", viewer_home=frozenset([session]),
                worker_created=set(), done_limit=1)
            assert (tid in {t.id for t in cards}) is mine
            assert kanban_session_closeout.header_counts(home, [session])[1] == int(mine)
        index.resync()
        assert tid in {r["id"] for r in index.open_cards([fresh.session_id])}
        assert tid not in {r["id"] for r in index.open_cards([other.session_id])}


def test_unreadable_store_keeps_legacy_guard(home, monkeypatch):
    from tests.hermes_cli.test_kanban_card_home_columns import chat

    rec.switch(home, conversations="on", card_homes="on")
    chat("A", "old")
    with kb.connect_closing() as conn:
        tid = card(conn, "old")
        assert home_of(conn, tid)[1]
        monkeypatch.setattr(conversations, "conversations_db_path", lambda: home / "absent.db")
        with kb.mutation_actor(session_ids=["old"], profile="reader"):
            assert kb.check_home_session(conn, tid, "block") is None
        with kb.mutation_actor(session_ids=["other"], profile="reader"):
            with pytest.raises(kb.ForeignSessionMutationError):
                kb.check_home_session(conn, tid, "block")
        assert not (home / "absent.db").exists()


def test_on_ignores_body_identity_and_keeps_operator_gate(home):
    from hermes_cli import kanban_overlap

    rec.switch(home, conversations="on", card_homes="on")
    assert kanban_overlap.origin_session("origin: discord · session 20260930_180500_aaaaaa1", "real") == "real"
    with kb.connect_closing() as conn:
        tid = card(conn, "operator:default")
        assert home_of(conn, tid)[0] == "operator"
        with kb.mutation_actor(session_ids=["s"], profile="default"):
            assert kb.check_home_session(conn, tid, "block") is None
        with kb.mutation_actor(session_ids=["s"], profile="reader"):
            with pytest.raises(kb.ForeignSessionMutationError):
                kb.check_home_session(conn, tid, "block")


def test_live_resume_uses_bound_route(home):
    from gateway.session_context import scoped_session_key
    from tests.hermes_cli.test_kanban_card_home_columns import chat, key

    rec.switch(home, conversations="on", card_homes="on")
    chat("A", "shared")
    with kb.connect_closing() as conn:
        tid = card(conn, "shared")
        chat("B", "shared")
        with kb.mutation_actor(session_ids=["shared"], profile="reader"):
            with scoped_session_key(key("A")):
                assert kb.check_home_session(conn, tid, "block") is None
            with scoped_session_key(key("B")), pytest.raises(kb.ForeignSessionMutationError):
                kb.check_home_session(conn, tid, "block")
            with pytest.raises(kb.ForeignSessionMutationError):
                kb.check_home_session(conn, tid, "block")


def test_list_home_does_not_expand_resumed_parent(lineage, monkeypatch):
    import json
    from hermes_cli import kanban
    from tests.hermes_cli.test_kanban_card_home_columns import chat
    from tests.hermes_cli.test_kanban_home_lineage import A, B

    rec.switch(lineage, conversations="on", card_homes="on")
    chat("111", A)
    with kb.connect_closing() as conn:
        mine = card(conn, A)
        chat("111", B)
        assert A in kb.home_ids(B)
        chat("222", A)
        foreign = card(conn, A)
        assert home_of(conn, mine)[1] != home_of(conn, foreign)[1]
    monkeypatch.setenv("HERMES_SESSION_ID", B)
    ids = {t["id"] for t in json.loads(kanban.run_slash("--board default list --home --json"))}
    assert mine in ids and foreign not in ids


def test_resumed_comment_reaches_original_chat(wake_env):
    import asyncio
    from hermes_constants import get_hermes_home
    from tests.gateway.test_kanban_owner_wake import _card, _comment, _comment_state, _one_turn, _parked
    from tests.hermes_cli.test_kanban_card_home_columns import chat

    rec.switch(get_hermes_home(), conversations="on", card_homes="on")
    owner = wake_env["owner"]
    old = "previous"
    conversations.upsert(owner.origin, profile="default", session_key=owner.session_key, session_id=old)
    tid = _card(wake_env, session=old)
    conversations.upsert(owner.origin, profile="default", session_key=owner.session_key, session_id=owner.session_id)
    chat("B", old)
    _parked(tid)
    _comment(wake_env, tid, "foreign note", session=old)
    # Both chats now run the same transcript. The saved comment must still
    # be attributed to B, and A's own comment must not wake it.
    from gateway.session_context import scoped_session_key

    conversations.upsert(owner.origin, profile="default", session_key=owner.session_key, session_id=old)
    with scoped_session_key(owner.session_key):
        _comment(wake_env, tid, "owner note", session=old)
    conversations.upsert(owner.origin, profile="default", session_key=owner.session_key, session_id=owner.session_id)
    chat("B", "another")
    state = _comment_state(wake_env)
    assert asyncio.run(kanban_owner_wake.tick(wake_env["runner"], now=1000.0, state=state)) == 1
    text = _one_turn(wake_env, wake_env["adapter"].handled)
    assert "foreign note" in text and "owner note" not in text


@pytest.mark.platforms("posix")
@pytest.mark.parametrize("remote", [False, True])
def test_idle_slash_shared_transcript(hosts, remote):
    from tests.hermes_cli.test_kanban_coordinator import _board_on_b_stale_copy_on_a
    from tests.gateway.test_kanban_dispatch_pause_chat import _runner, _send
    from tests.hermes_cli.test_kanban_card_home_columns import chat, key

    _board_on_b_stale_copy_on_a(hosts)
    rec.switch(hosts("b"), conversations="on", card_homes="on")
    chat("A", "s-chat")
    with kb.connect_closing() as conn:
        tid = card(conn, "s-chat")
    chat("B", "s-chat")
    if remote:
        hosts("a")
    runner = _runner(None)
    for name in ("B", "A"):
        runner._session_key_for_source = lambda source, route=key(name): route
        reply = _send(runner, "/kanban --board default list --home --json")
        assert (tid in reply) == (name == "A"), reply
        reply = _send(runner, f"/kanban block {tid} --kind needs_input 'Need: x. Why: y. How to reply: z.'")
        assert ("refused block" in reply) == (name == "B"), reply
        hosts("b")
        with kb.connect_closing() as conn:
            assert (kb.get_task(conn, tid).status == "blocked") == (name == "A"), reply
        if remote:
            hosts("a")


def test_page_recorded_route_survives_shared_session(home, monkeypatch):
    from gateway import kanban_watchers as watchers
    from tests.gateway.test_kanban_needs_input_pager import CHAN, ORIGIN
    from tests.hermes_cli.test_kanban_card_home_columns import chat

    rec.switch(home, conversations="on", card_homes="off")
    with kb.connect_closing() as conn:
        tid = card(conn, "shared", priority=1, body=ORIGIN)
        assert kb.block_task(conn, tid, reason="which option?", kind="needs_input")
        assert kb.needs_input_page_candidates(conn)[0]["channel"] == CHAN
        rec.switch(home, conversations="on", card_homes="on")
        assert not kb.needs_input_page_candidates(conn)
        chat(CHAN, "shared")
        kb._kbn.record_home(conn, tid)
        chat("222222222222222222", "shared")
        item, = kb.needs_input_page_candidates(conn)
    sent = []
    monkeypatch.setattr(watchers, "_alert_notify_script", lambda: "unused")
    monkeypatch.setattr(watchers, "_notify_send", lambda script, msg, args, **kw: sent.append((args, kw["profile"])) or True)
    assert watchers._send_needs_input_page("default", item)
    assert sent == [(["--target", CHAN], "default")]
