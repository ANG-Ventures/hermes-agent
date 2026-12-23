"""The classic CLI's reads through the gateway session store answer with the arguments the CLI passes.

Parity slice 3 lost three fork reads when ``SurfaceLabelReader`` stopped wrapping a ``SessionDB``:
``include_timestamp`` (every ``--resume`` / ``-c`` died with a TypeError, and ``/undo N`` / ``/redo`` kept the
undone turns in the live history because that reload swallows errors), ``prompt_refresh_epoch``, and
``most_recent_interrupt_close_session``, which the merge left as dead code under another function's return."""
import pytest

from persistence_assembly import open_persistence, open_persistence_reader, profile_scope
from tests.fixtures.storage_holder import raw_holder
from tests.fixtures.storage_seed import seed_messages, seed_session
from hermes_cli.gateway_session_store import _READS, SurfaceLabelReader

# Answered by ``GatewaySessionStore`` itself, before it looks at the reader.
_SERVED_BY_THE_STORE = {"sanitize_title", "session_yolo_enabled"}


@pytest.fixture
def reader(tmp_path):
    db = open_persistence(profile_scope(home=tmp_path))
    seed_session(db, "s1", "local", title="cut off")
    _, tail = seed_messages(db, "s1", {"role": "user", "content": "a", "timestamp": 100.0},
                            {"role": "assistant", "content": "b"})
    raw_holder(db)._execute_write(lambda conn: conn.execute("UPDATE sessions SET created_source='cli'"))
    db.fork.update_message_finish_reason("s1", tail, "interrupt_close")
    db.close()
    with open_persistence_reader(tmp_path / "state.db") as store:
        yield SurfaceLabelReader(store)


def test_every_read_the_store_forwards_exists_on_the_reader(reader):
    missing = sorted(name for name in _READS - _SERVED_BY_THE_STORE if not callable(getattr(reader, name, None)))
    assert missing == []


def test_a_transcript_read_takes_the_forks_timestamp_switch(reader):
    stamped = reader.get_messages_as_conversation("s1", include_timestamp=True, repair_alternation=True)
    assert [m["content"] for m in stamped] == ["a", "b"] and stamped[0]["timestamp"] == 100.0
    bare = reader.get_messages_as_conversation("s1", include_timestamp=False)
    assert [m["content"] for m in bare] == ["a", "b"] and not any("timestamp" in m for m in bare)


def test_the_interrupted_session_nudge_finds_a_cli_row(reader):
    assert reader.most_recent_interrupt_close_session(source="telegram") is None
    # The gateway stores the CLI's rows as ``local`` with ``created_source='cli'``: main's label finds them.
    assert reader.most_recent_interrupt_close_session(source="cli")["id"] == "s1"


def test_the_prompt_refresh_epoch_is_read(reader):
    assert reader.prompt_refresh_epoch("s1") == 0  # never requested
