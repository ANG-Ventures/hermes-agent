"""Chat ownership survives /new and a merge, not a resume in another chat."""
import pytest

from gateway import kanban_home_route, kanban_owner_wake
from hermes_cli import conversations, kanban_db as kb, kanban_home_index as index
from tests.gateway.test_conversation_writer import _discord, _open, _settled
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
        index.resync()
        assert tid in {r["id"] for r in index.open_cards([fresh.session_id])}
        assert tid not in {r["id"] for r in index.open_cards([other.session_id])}
