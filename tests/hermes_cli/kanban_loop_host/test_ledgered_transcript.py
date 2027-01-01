"""A ledgered session in a worker's store: an empty one is left out, one with messages refuses the store (t_9855313c)."""
from __future__ import annotations

import pytest

from persistence.conversation.messages import NewMessage
from persistence.conversation.sessions import NewSession
from persistence_assembly import open_persistence, profile_scope
from hermes_cli import kanban_loop_stub as stub_mod

from tests.fixtures.storage_seed import seed_admission
from tests.hermes_cli.test_kanban_loop_host import COMMIT, _packed, _profile_rows, _run_store

pytestmark = pytest.mark.platforms("linux", "macos")


@pytest.mark.parametrize("messages", [0, 1])
def test_only_an_empty_ledgered_session_is_left_out_of_the_transcript(card, tmp_path, capsys, messages):
    with open_persistence(profile_scope()) as store:
        assert store.sessions.count_sessions() == 0         # the first use makes the file
    path = _run_store(tmp_path / "run")
    with open_persistence(profile_scope(home=path.parent)) as store:
        store.sessions.create(NewSession(session_id="local-1", source="kanban"))
        for _ in range(messages):
            store.messages.append("local-1", NewMessage.from_live({"role": "user", "content": "kept"}))
        seed_admission(store, "local-1", "request")
    assert stub_mod.Stub(COMMIT).on_transcript(_packed(path.read_bytes())) is (not messages)
    out = capsys.readouterr().out
    if messages:
        assert "transcript refused" in out and "SessionLedgered" in out
        assert _profile_rows() == []
    else:
        assert "transcript: 2 added, 0 present, of 2 sessions\n" in out
        assert [r[0] for r in _profile_rows()] == ["run-a", "run-b"]
