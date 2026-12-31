"""Contract cases for ``context_forget_due`` and ``settle_context_forget``: which deleted chats the context engine's own store may still hold."""

from __future__ import annotations

from persistence.conversation.sessions import NewSession


def _chats(store, *session_ids):
    for session_id in session_ids:
        store.sessions.create(NewSession(session_id=session_id, source="cli"))


def test_a_users_delete_is_owed_until_it_is_settled(backend, scope_a, tmp_path):
    store = backend.open(scope_a)
    _chats(store, "a", "b", "kept")
    assert store.maintenance.context_forget_due() == {}
    store.sessions.delete("a", media_root=str(tmp_path))
    first = store.maintenance.context_forget_due()
    assert set(first) == {"a"}
    store.sessions.delete_many(["b"], media_root=str(tmp_path))
    # CONTRACT: settling takes off only what an earlier read named.
    store.maintenance.settle_context_forget(first)
    assert set(store.maintenance.context_forget_due()) == {"b"}


def test_a_token_of_an_earlier_delete_settles_nothing(backend, scope_a, tmp_path):
    store = backend.open(scope_a)
    _chats(store, "a")
    store.sessions.delete("a", media_root=str(tmp_path))
    store.maintenance.settle_context_forget({"a": "another delete"})
    assert set(store.maintenance.context_forget_due()) == {"a"}


def test_a_sweep_owes_nothing(backend, scope_a, tmp_path):
    # CONTRACT: housekeeping leaves the context engine's store as it is.
    store = backend.open(scope_a)
    _chats(store, "empty")
    store.sessions.end("empty", "done")
    assert store.sessions.delete_empty(media_root=str(tmp_path)) == ("empty",)
    assert store.maintenance.context_forget_due() == {}


def test_a_deleted_chat_can_be_owed_again_and_one_that_came_back_is_no_deleted_chat(backend, scope_a, tmp_path):
    store = backend.open(scope_a)
    _chats(store, "b", "a", "empty", "kept")
    store.sessions.end("empty", "done")
    store.sessions.delete_empty(media_root=str(tmp_path))
    store.sessions.delete_many(["b", "a"], media_root=str(tmp_path))
    store.maintenance.settle_context_forget(store.maintenance.context_forget_due())
    # CONTRACT: the user's deletes only, in a fixed order, whatever is still owed for them.
    assert store.maintenance.deleted_chats() == ("a", "b") and store.maintenance.context_forget_due() == {}
    store.maintenance.owe_context_forget(["a"])
    assert set(store.maintenance.context_forget_due()) == {"a"}


def test_a_deleted_chat_that_came_back_and_was_swept_is_no_deleted_chat_until_it_is_deleted_again(backend, scope_a, tmp_path):
    store = backend.open(scope_a)
    _chats(store, "a")
    store.sessions.delete("a", media_root=str(tmp_path))
    store.maintenance.settle_context_forget(store.maintenance.context_forget_due())
    store.routing.record_session_peer("a", source="cli", session_key="key")
    store.sessions.end("a", "done")
    assert store.sessions.delete_empty(media_root=str(tmp_path)) == ("a",)
    # CONTRACT: what the context engine stored after the chat came back is not of a deleted chat; the id stays fenced.
    assert store.maintenance.deleted_chats() == () and store.maintenance.came_back(["a", "never"]) == {"a"}
    store.routing.record_session_peer("a", source="cli", session_key="key")
    assert store.maintenance.came_back(["a"]) == {"a"}
    store.sessions.delete("a", media_root=str(tmp_path))
    assert store.maintenance.deleted_chats() == ("a",) and store.maintenance.came_back(["a"]) == set()
