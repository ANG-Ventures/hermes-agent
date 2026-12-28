"""Message-id blocks through the profile-repair door: ``take_session_id_block`` and ``session_for_message_id``."""

from __future__ import annotations

import pytest

from persistence import PermanentStoreError
from persistence.core.admin import PHYSICAL_ADMIN, SESSION_ID_BLOCK, AdminUnsupported
from tests.fixtures.storage_seed import seed_messages, seed_session


def test_each_block_is_one_block_above_the_last_and_names_its_session(backend, scope_a, scope_b):
    store = backend.open(scope_a)
    seed_session(store, "one", "telegram")
    own_ids = seed_messages(store, "one", {"role": "user", "content": "hello"}, {"role": "assistant", "content": "hi"})
    admin = backend.open_profile_repair(scope_a, read_only=False)
    if not backend.capabilities.physical_admin:
        # CONTRACT: a backend without physical admin answers the door; the verbs do not exist there.
        assert isinstance(admin, AdminUnsupported) and admin.capability == PHYSICAL_ADMIN
        return
    admin.prepare_session_files()  # the store has no block table until its home is prepared for session files
    first, second = admin.take_session_id_block("one"), admin.take_session_id_block("two")
    # CONTRACT: a block starts on a multiple of the block size, above every id the store gave out and one block above the block before it.
    assert first % SESSION_ID_BLOCK == 0 and first > max(own_ids)
    assert second == first + SESSION_ID_BLOCK
    # CONTRACT: an id names the session of the block it lies in; an id the store numbered itself, or past the last block, names none.
    reader = backend.open_profile_repair(scope_a, read_only=True)
    assert [reader.session_for_message_id(i) for i in (first, second - 1, second, second + SESSION_ID_BLOCK - 1)] == ["one", "one", "two", "two"]
    assert [reader.session_for_message_id(i) for i in (*own_ids, first - 1, second + SESSION_ID_BLOCK)] == [None] * (len(own_ids) + 2)
    # CONTRACT: taking a block changes no message and no other profile's store, and a read-only handle takes none.
    assert [row.content for row in store.messages.read_transcript("one")] == ["hello", "hi"]
    other = backend.open_profile_repair(scope_b, read_only=False)
    other.prepare_session_files()
    assert other.take_session_id_block("one") == SESSION_ID_BLOCK
    with pytest.raises(PermanentStoreError):
        reader.take_session_id_block("three")
    assert admin.take_session_id_block("three") == second + SESSION_ID_BLOCK
