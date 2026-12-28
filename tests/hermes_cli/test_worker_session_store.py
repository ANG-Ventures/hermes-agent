"""A kanban worker's CLI store answers the resume, title and empty-session calls the classic CLI makes on it.

Parity slice 3 left workers on upstream's plugin stand-in, which raises AttributeError for each (t_4ef80608)."""
from types import SimpleNamespace

import pytest

from agent.agent_init_session import stand_in_interface
from cli import HermesCLI

pytestmark = pytest.mark.usefixtures("execution_from_env")  # the tests play a worker by its variables


@pytest.fixture
def worker(monkeypatch):
    monkeypatch.setenv("HERMES_KANBAN_TASK", "t_worker")
    cli = SimpleNamespace(session_id="w1", conversation_history=[])
    HermesCLI._init_session_store(cli)
    db = cli._session_db
    db.create_session("w1", source="kanban")
    db.set_session_title("w1", "the card")
    db.append_message("w1", role="user", content="hi")
    db.create_session("w2", source="kanban")
    yield cli
    db.close()


def test_a_worker_resumes_and_titles_its_own_session(worker):
    db = worker._session_db
    assert HermesCLI._title_session_id(worker) == "w1"
    assert db.get_session_title("w1") == "the card"
    assert HermesCLI._resume_history_limit_error(worker) is None
    db.assert_resume_safe("w1")
    model, display = db.get_resume_conversations("w1")
    assert [m["content"] for m in model] == [m["content"] for m in display] == ["hi"]


def test_only_the_empty_session_is_pruned(worker):
    assert HermesCLI._discard_session_if_empty(worker, "w1") is False
    assert HermesCLI._discard_session_if_empty(worker, "w2") is True
    assert worker._session_db.get_session("w1") and worker._session_db.get_session("w2") is None


def test_the_agent_still_writes_through_the_workers_handle(worker):
    assert stand_in_interface(worker._session_db) is worker._session_db._store
    with pytest.raises(AttributeError):
        worker._session_db.no_such_verb
