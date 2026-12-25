"""t_13875be7: a fork child keeps the inherited conversation when its turn's lease meets a busy state.db.

The child's session row is reserved before its first turn (``_reserve_child_transcript``) and never holds the
parent's rows. A busy store makes the turn reload that session after admission; the reload replaced the
inherited history, so the child ran on its brief alone. Real store, real lock, real request path: only the
provider call is patched.
"""
from __future__ import annotations

import copy
import json
import sqlite3
from contextlib import ExitStack
from unittest.mock import MagicMock, patch

import pytest

from agent.subagents.child_run import _schema_retry_history
from persistence.core.errors import StoreContention
from tests.fixtures.storage_read import session_row, transcript_rows
from tests.tools.test_delegate_tool_fork_mode import _anthropic_response, _build, _patches
from tests.tools.test_fork_turn_prefix import HIST, _drive, _parent
from tools import delegate_tool_fork as fork

pytestmark = pytest.mark.usefixtures("no_endpoint_probes")

_INHERITED = "The Kestrel canary is at 12 percent."


@pytest.fixture
def forked(tmp_path):
    """(child, state.db path): a fork of an idle parent, its own row reserved and empty."""
    parent = _parent(tmp_path, "busy")
    _drive(parent, HIST["control"], [lambda: _anthropic_response("PARENT_DONE")])
    child = _build(parent)
    try:
        assert child._inherit_mode == "fork" and child._session_db_reserved is True
        assert session_row(child.persistence, child.session_id) is not None
        assert transcript_rows(child.persistence, child.session_id) == []
        yield child, tmp_path / "busy" / "state.db"
    finally:
        child.close()
        parent.close()


def _turn(child, db_path, text, history, *, busy, **patches):
    """One real child turn; with ``busy`` another connection holds the write lock through the first lease
    attempt. Returns (result, [request messages as JSON])."""
    sent, repository = [], type(child.persistence.coordination)
    real_acquire, contended = repository.try_acquire_turn_lease, []

    def acquire(self, **kwargs):
        if not busy or contended:
            return real_acquire(self, **kwargs)
        writer = sqlite3.connect(db_path, isolation_level=None)
        writer.execute("BEGIN IMMEDIATE")
        try:
            return real_acquire(self, **kwargs)
        except StoreContention:
            contended.append(True)
            raise
        finally:
            writer.execute("ROLLBACK")
            writer.close()

    def create(kwargs, **_kw):
        sent.append(json.dumps(kwargs["messages"], default=str))
        return _anthropic_response(f"child reply {len(sent)}")

    with ExitStack() as st:
        _patches(st)
        st.enter_context(patch.object(repository, "try_acquire_turn_lease", acquire))
        st.enter_context(patch.object(child, "_create_request_anthropic_client", return_value=MagicMock()))
        st.enter_context(patch.object(child, "_anthropic_messages_create", side_effect=create))
        st.enter_context(patch.object(child, "_save_trajectory"))
        st.enter_context(patch.object(child, "_cleanup_task_resources"))
        try:
            result = child.run_conversation(text, conversation_history=history)
        finally:
            assert bool(contended) is busy
    return result, sent


def _stored(child):
    return [row["content"] for row in transcript_rows(child.persistence, child.session_id)]


def test_first_turn_on_a_busy_store_keeps_the_inherited_history(forked):
    child, db_path = forked
    frame, history = fork.fork_run_inputs(child, "verify the canary")
    result, sent = _turn(child, db_path, frame, history, busy=True)
    assert _INHERITED in sent[0] and "PARENT_DONE" in sent[0] and "BOOMERANG FORK" in sent[0]
    # The kept rows stay the parent's: neither the child's result nor its session holds them.
    own = fork.strip_inherited_from_result(result, history)["messages"]
    assert [m["role"] for m in own] == ["user", "assistant"]
    assert len(_stored(child)) == 2 and _INHERITED not in json.dumps(_stored(child))


def test_correction_turn_on_a_busy_store_keeps_inherited_and_own_rows(forked):
    """The one later turn of a fork child: by now its session holds its own rows, so the reload is not empty."""
    child, db_path = forked
    frame, history = fork.fork_run_inputs(child, "verify the canary")
    result, _ = _turn(child, db_path, frame, history, busy=False)
    result = fork.strip_inherited_from_result(result, history)
    _, sent = _turn(child, db_path, "return valid JSON", _schema_retry_history(child, result), busy=True)
    assert sent[0].count(_INHERITED) == 1 and sent[0].count("BOOMERANG FORK") == 1
    assert "child reply 1" in sent[0] and "return valid JSON" in sent[0]
    assert len(_stored(child)) == 4 and _INHERITED not in json.dumps(_stored(child))


def test_first_turn_whose_reload_fails_never_reaches_the_model(forked):
    """No history can be proven: the turn raises (the supervisor reports the child as failed)."""
    child, db_path = forked
    frame, history = fork.fork_run_inputs(child, "verify the canary")
    messages, sent = type(child.persistence.messages), []
    with patch.object(messages, "read_conversation", side_effect=StoreContention("database is locked")), \
            pytest.raises(StoreContention):
        _, sent = _turn(child, db_path, frame, copy.deepcopy(history), busy=True)
    assert sent == [] and _stored(child) == []
