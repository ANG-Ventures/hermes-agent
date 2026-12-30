"""Single-part provenance at the last trusted producer, before the first durable write."""
from types import SimpleNamespace

import pytest

from agent.turn_context import _stage_turn_user_message
from gateway.config import Platform
from gateway.platforms.base import MessageEvent, merge_pending_message_event
from gateway.platforms.api_server_openai_routes import _parse_conversation_history
from gateway.run_goals import GatewayGoalsMixin
from gateway.run_turn_persistence import GatewayTurnPersistenceMixin
from gateway.session import SessionSource
from gateway.session_context import _SESSION_TURN_EVENT
from gateway.session_results import run_as_claimed
from persistence_assembly import open_persistence, profile_scope
from tests.fixtures.storage_read import conversation
from tests.fixtures.storage_seed import seed_messages, seed_session
from tools.delegate_tool_fork import fork_run_inputs


def _stage(agent, text, **kwargs):
    return _stage_turn_user_message(agent, text, None, None, None, None, None)[0]


def _gateway(event):
    agent = SimpleNamespace()
    agent.run_conversation = lambda text, **kw: _stage(agent, text, **kw)
    token = _SESSION_TURN_EVENT.set(event)
    try:
        row = run_as_claimed(agent, event.text, {})
    finally:
        _SESSION_TURN_EVENT.reset(token)
    prepared = SimpleNamespace(persist_user_message=None, message_text=event.text, persist_user_timestamp=None,
                               persist_user_display_kind=None, persistence_owner=None)
    fallback = GatewayTurnPersistenceMixin._hmwa_user_transcript_entry(event, prepared, 1)
    assert row.get("origin") == fallback.get("origin")
    assert row["content"] == fallback["content"] == event.text
    return row


def _events():
    source = SessionSource(Platform.TELEGRAM, "chat")
    for kind in ("kanban", "goal", "process", "cron"):
        yield GatewayGoalsMixin._synthetic_prompt_event(source, "same", internal=True, wake_kind=kind)
    yield MessageEvent(text="same", source=source, metadata={"origin": "wake"})
    steer = MessageEvent(text="same", source=source)
    steer._leftover_steer = True
    yield steer


def test_single_part_store(tmp_path):
    child = SimpleNamespace(platform="subagent", _fork_history=[])
    frame, _ = fork_run_inputs(child, "same")
    rows = [_gateway(event) for event in _events()] + [_stage(child, frame)]
    db = open_persistence(profile_scope(home=tmp_path))
    try:
        for i, row in enumerate(rows):
            seed_session(db, str(i), "cli")
            seed_messages(db, str(i), row)
        assert [conversation(db, str(i))[0].get("origin") for i in range(len(rows))] == [
            "wake", "continuation", "wake", "cron", "human", "steer", "branch_task"]
    finally:
        db.close()


@pytest.mark.parametrize("claim", [{}, {"origin": "human"}])
def test_client_history(tmp_path, claim):
    history, error = _parse_conversation_history([{"role": "user", "content": "same", **claim}])
    assert error is None
    db = open_persistence(profile_scope(home=tmp_path))
    try:
        seed_session(db, "api", "api_server")
        seed_messages(db, "api", *history)
        assert conversation(db, "api")[0].get("origin") == "client"
    finally:
        db.close()


def test_merged_and_admitted_are_unknown():
    from gateway.session_queue_batch import compile_claim, claimed_goal_reply
    wake, goal, _, _, person, _ = _events()
    for event in (wake, goal):
        merge_pending_message_event({"s": event}, "s", person, merge_text=True)
        assert event.text == "same\nsame"
        assert "origin" not in _gateway(event)
    user = dict(request_id="ask", payload={"text": "same"}, principal_id="human", seq=1)
    notice = dict(admission_id="job", payload={"text": "done", "local_automation_v1": {"identity": "job"}})
    for claim in (user, compile_claim(user, [user, notice])):
        event = MessageEvent(text=claim["payload"]["text"], source=person.source)
        event._goal_reply = claimed_goal_reply(claim)
        assert "origin" not in _gateway(event)


@pytest.mark.parametrize("retired", [False, True])
def test_retry_of_pre_origin_chat_history(api, owner, retired):
    from agent.route_note_ingest import relabel_client_history
    from gateway.session_api_turn import admit_api_turn
    from persistence.authority.runtime import Delete
    from persistence.core.errors import AuthorityRefusal

    prior = [{"role": "user", "content": "prior"}, {"role": "assistant", "content": "reply"}]
    args = dict(session_id="retry", request_id="chat:scope:once", user_message="next")
    original = admit_api_turn(api, conversation_history=prior, **args)[2]
    store = owner.persistence
    if retired:
        claimed = store.admissions.claim(epoch=owner.epoch, session_id="retry")
        store.admissions.settle(epoch=owner.epoch, admission_id=claimed.admission_id,
                                generation=claimed.generation, outcome="completed")
        session = store.sessions.get("retry")
        store.runtime.mutate(owner.epoch, principal_id="api", session_id="retry", request_id="delete",
                             expected_revision=session.runtime_revision, expected_generation=session.runtime_generation,
                             command=Delete(), owner=None)

    stamped = relabel_client_history(prior)
    retry = admit_api_turn(api, conversation_history=stamped, **args)[2]
    assert retry["admission_id"] == original["admission_id"]
    if not retired:
        assert retry["payload"]["api_turn_v1"]["history"] == prior
    for changed in ([dict(stamped[0], content="edited"), stamped[1]], stamped[:1]):
        with pytest.raises(AuthorityRefusal, match="admission_conflict"):
            admit_api_turn(api, conversation_history=changed, **args)
    with pytest.raises(AuthorityRefusal, match="admission_conflict"):
        admit_api_turn(api, conversation_history=stamped, relay_metadata={"origin": "client"}, **args)
    for surface in ("hud", "voice-live"):
        payload = dict(original["payload"], surface_v1={"surface": surface})
        with pytest.raises(AuthorityRefusal, match="admission_conflict"):
            store.admissions.admit(epoch=owner.epoch, principal_id="api", session_id="retry",
                                   request_id=args["request_id"], payload=payload)


def test_retry_preserves_client_fields_and_original_stamp(api, owner):
    from gateway.session_api_turn import admit_api_turn
    from persistence.core.errors import AuthorityRefusal

    history, error = _parse_conversation_history([{"role": "user", "content": "prior", "origin": "human"}])
    assert error is None
    args = dict(session_id="retry", request_id="chat:scope:once", user_message="next", conversation_history=history)
    first = admit_api_turn(api, relay_metadata={"other": 1, "origin": "client"}, **args)[2]
    assert first["payload"]["api_turn_v1"]["history"][0]["origin"] == "client"
    with pytest.raises(AuthorityRefusal, match="admission_conflict"):
        admit_api_turn(api, relay_metadata={"other": 1}, **args)
