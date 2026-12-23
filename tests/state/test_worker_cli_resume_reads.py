"""A kanban worker's CLI keeps its own store, ``hermes_state_registry.acquire()`` (cli.py ``_init_session_store``).

Slice 3 made that store a stand-in with the plugin guide's methods only, so ``hermes chat --resume`` in a worker
raised TypeError on ``include_timestamp``, and with that repaired read the emptied head of a compacted session
(the missing verb is swallowed by ``_compression_descendant``). t_b61ffeec.
"""

import pytest

from persistence.conversation.messages import ResumeTooLarge
from persistence_assembly import open_persistence, profile_scope
from tests.fixtures.storage_seed import seed_messages, seed_session


@pytest.fixture
def worker_cli(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    with open_persistence(profile_scope(home=tmp_path)) as store:
        seed_session(store, "head", "cli", end_reason="compression")
        seed_session(store, "tip", "cli", parent_session_id="head")
        seed_messages(store, "tip", {"role": "user", "content": "carry on", "timestamp": 1_700_000_000.0},
                      {"role": "assistant", "content": "done", "timestamp": 1_700_000_005.0})
    from cli import HermesCLI
    from hermes_state_registry import acquire
    cli = HermesCLI.__new__(HermesCLI)
    cli.session_id, cli._session_db, cli.conversation_history = "head", acquire(tmp_path / "state.db"), []
    cli._resumed, cli.tool_progress_mode, cli.agent, cli._explicit_model_override = True, "off", None, True
    yield cli
    cli._session_db.close()


def test_a_resumed_worker_continues_the_compacted_session_at_its_tip(worker_cli):
    assert worker_cli._load_resumed_history_late()
    assert worker_cli.session_id == "tip"
    assert [(m["content"], m["timestamp"]) for m in worker_cli.conversation_history] == [
        ("carry on", 1_700_000_000.0), ("done", 1_700_000_005.0)]


def test_a_worker_resume_is_held_to_the_resume_limit(worker_cli, monkeypatch):
    monkeypatch.setattr("storage_limits.resolved_max_resume_messages", lambda *a, **k: 1)
    with pytest.raises(ResumeTooLarge):
        worker_cli._session_db.assert_resume_safe("tip", tip_only=True)
    assert not worker_cli._load_resumed_history_late()


def test_include_timestamp_false_leaves_the_times_out(worker_cli):
    db = worker_cli._session_db
    assert all("timestamp" in row for row in db.get_messages_as_conversation("tip"))
    assert not any("timestamp" in row for row in db.get_messages_as_conversation("tip", include_timestamp=False))
    model, display = db.get_resume_conversations("tip")
    assert [m["content"] for m in model] == [m["content"] for m in display] == ["carry on", "done"]
    assert db.get_compression_tip("head") == "tip"
