"""The text of a deleted chat is in neither ``state.db`` nor its ``-wal`` after the delete and a checkpoint.

SQLite frees a deleted row's pages without clearing them, so the text stayed readable in the file until they were
reused. Single words of it can stay in the full-text index until its segments merge; its sentences do not."""
import pytest

from persistence.conversation.messages import NewMessage, ReplaceMode
from persistence.conversation.sessions import NewSession
from persistence_assembly import open_persistence, profile_scope
from tests.fixtures.storage_holder import raw_holder

SAID = "the heron walked past the lighthouse"
KEPT = "a bittern stayed"
#: One row inside a page, one over a few pages, one over many: the text of the last two is on overflow pages.
REPEATS = (1, 40, 600)


def _said(text):
    return [NewMessage(role="user", content=" ".join(f"{turn}.{i} {text}" for i in range(REPEATS[turn % 3])))
            for turn in range(30)]


@pytest.fixture
def store(tmp_path):
    with open_persistence(profile_scope(home=tmp_path)) as store:
        for session_id, text in (("kept", KEPT), ("gone", SAID), ("gone too", SAID)):
            store.sessions.create(NewSession(session_id=session_id, source="cli"))
            for message in _said(text):
                store.messages.append(session_id, message)
        # Pages an ordinary write freed before the delete.
        store.messages.replace_transcript("gone", _said(SAID)[:9], ReplaceMode.DESTRUCTIVE)
        yield store


def _copies(store, tmp_path, text):
    raw_holder(store)._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    return sum(path.read_bytes().count(text.encode()) for path in tmp_path.glob("state.db*"))


@pytest.mark.parametrize("delete", [
    lambda sessions, ids, **where: [sessions.delete(session_id, **where) for session_id in ids],
    lambda sessions, ids, **where: sessions.delete_many(ids, **where),
], ids=["one by one", "bulk"])
def test_a_deleted_chats_sentences_are_not_in_the_files(store, tmp_path, delete):
    kept = _copies(store, tmp_path, KEPT)
    assert _copies(store, tmp_path, SAID) > 0 and kept > 0
    delete(store.sessions, ["gone", "gone too"], media_root=str(tmp_path / "media"))
    assert _copies(store, tmp_path, SAID) == 0
    assert _copies(store, tmp_path, KEPT) == kept
