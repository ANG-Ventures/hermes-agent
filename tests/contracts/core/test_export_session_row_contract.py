"""``export_session_row`` through the profile-repair door: one session's row, without its messages, for a store that needs it as a parent."""

from __future__ import annotations

import pytest

from persistence import SessionLedgered
from persistence.core.admin import PHYSICAL_ADMIN, AdminUnsupported
from tests.fixtures.storage_seed import seed_admission, seed_messages, seed_session, seed_usage


def _repair(backend, scope, *, read_only):
    admin = backend.open_profile_repair(scope, read_only=read_only)
    if not backend.capabilities.physical_admin:
        # CONTRACT: a backend without physical admin answers the door; the verb does not exist there.
        assert isinstance(admin, AdminUnsupported) and admin.capability == PHYSICAL_ADMIN
        return None
    return admin


@pytest.mark.parametrize("read_only", [True, False])
def test_the_row_comes_without_messages_or_usage(backend, scope_a, read_only):
    store = backend.open(scope_a)
    seed_session(store, "parent", "telegram", title="Parent", system_prompt="the prompt")
    store.sessions.update_tool_pin("parent", ["read_file", "terminal"])
    seed_messages(store, "parent", {"role": "user", "content": "hello"})
    seed_usage(store, "parent", model="m", input_tokens=7)
    admin = _repair(backend, scope_a, read_only=read_only)
    if admin is None:
        return
    moved, row = admin.export_session_for_move("parent"), admin.export_session_row("parent")
    assert moved["messages"] and moved["usage"] and moved["tool_pin"]
    # CONTRACT: the row payload is the move payload less its messages and usage; an absent session has none.
    assert row == {key: value for key, value in moved.items() if key not in ("messages", "usage")}
    assert row["system_prompt"] == "the prompt"
    assert admin.export_session_row("absent") is None


def test_a_ledgered_session_is_served_where_the_move_refuses_it(backend, scope_a):
    store = backend.open(scope_a)
    seed_session(store, "parent", "telegram")
    seed_admission(store, "parent", "request")
    admin = _repair(backend, scope_a, read_only=True)
    if admin is None:
        return
    with pytest.raises(SessionLedgered):
        admin.export_session_for_move("parent")
    # CONTRACT: the source keeps the session, so the gateway's ledger does not stop the read.
    assert admin.export_session_row("parent")["session"]["id"] == "parent"


def test_a_row_alone_never_replaces_a_resident_transcript(backend, scope_a):
    store = backend.open(scope_a)
    seed_session(store, "parent", "telegram")
    seed_messages(store, "parent", {"role": "user", "content": "one"})
    seed_usage(store, "parent", model="m", input_tokens=7)
    admin = _repair(backend, scope_a, read_only=False)
    if admin is None:
        return
    before = admin.export_session_for_move("parent")
    # CONTRACT: replacing needs the messages it puts in place; the refusal leaves every resident row.
    with pytest.raises(ValueError, match="messages"):
        admin.import_moved_session(admin.export_session_row("parent"), profile_name=scope_a.name, replace=True)
    assert admin.export_session_for_move("parent") == before
    # CONTRACT: a payload that says it has none still replaces.
    empty = {**before, "messages": [], "usage": []}
    assert admin.import_moved_session(empty, profile_name=scope_a.name, replace=True) == "replaced"
    assert admin.count_messages_all("parent") == 0


def test_a_child_written_beside_the_seeded_parent_lands_linked_in_the_first_store(backend, scope_a, scope_b):
    home, unit = backend.open(scope_a), backend.open(scope_b)
    seed_session(home, "parent", "telegram", title="Parent", system_prompt="the prompt")
    seed_messages(home, "parent", {"role": "user", "content": "one"}, {"role": "assistant", "content": "two"})
    seed_admission(home, "parent", "request")
    home_admin, unit_admin = (_repair(backend, scope, read_only=False) for scope in (scope_a, scope_b))
    if home_admin is None:
        return
    seed = home_admin.export_session_row("parent")
    assert unit_admin.import_moved_session(seed, profile_name=scope_a.name) == "imported"
    # CONTRACT: the seeded row holds no messages and is parent enough for a child's row.
    assert unit_admin.count_messages_all("parent") == 0
    seed_session(unit, "child", "subagent", parent_session_id="parent")
    seed_messages(unit, "child", {"role": "user", "content": "task"}, {"role": "assistant", "content": "done"})

    messages = home_admin.count_messages_all("parent")
    landed = [home_admin.import_moved_session(unit_admin.export_session_for_move(sid), profile_name=scope_a.name)
              for sid in ("parent", "child")]
    # CONTRACT: parents first, the resident parent is left as it was and the child arrives whole and linked.
    assert landed == ["present", "imported"]
    assert home_admin.export_session_row("parent") == seed
    assert home_admin.count_messages_all("parent") == messages == 2
    assert home.sessions.get("child").parent_session_id == "parent"
    assert [m.content for m in home.messages.read_conversation("child")] == ["task", "done"]
