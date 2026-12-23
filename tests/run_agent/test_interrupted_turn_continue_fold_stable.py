"""An interrupted turn followed by a new prompt folds two consecutive user rows into one; that pair
must have ONE byte form, the same on the live fold and on every restore from state.db (t_ae6fca17).

Case: Aegis session 20261204_050250_04e363bb, rows 1073901/1073902 (21:27 PST 2026-12-17). The turn
"no i dont see ..." (api_content: timestamp + text + memory-context) was cut off mid API call, then
/model ran and "Continue" arrived. The first call after the switch carried a route note on the folded
row (model-route-changes.log 21:27:48, api:1), 47 chars, 49 B JSON; the gateway history has no row id, so the note was
never written and the restore at 21:40:53 re-folded the stored pair without it (5151 B -> 5102 B), and
the next request read 80,756 of 398,178 tokens from cache.
Real flush, real SessionDB reload, real gateway replay builder, real prefix guard.
"""

import copy
import time
from unittest.mock import patch

import pytest

import gateway.run as gateway_run
from gateway.run import _build_gateway_agent_history
from plugins.blackbox.prefix_guard import compare, fingerprint_request
from hermes_state import SessionDB
from tests.agent.test_tool_call_incremental_persistence import (
    _attach_real_session_db,
    _make_agent,
    _mock_response,
)

_TS_ON = {"gateway": {"message_timestamps": {"enabled": True}}}
MEMORY = (
    "<memory-context>\n[System note: The following is recalled memory context, NOT new user input.]\n"
    "- climate-control: Control Nest thermostat via natural language.\n</memory-context>"
)


@pytest.fixture(autouse=True)
def _timestamps_enabled():
    with patch.object(gateway_run, "_load_gateway_config", return_value=_TS_ON):
        yield


def _reload_replay(db_path, session_id):
    db = SessionDB(db_path=db_path)
    try:
        rows = db.get_messages_as_conversation(session_id, include_timestamp=True, repair_alternation=True)
    finally:
        db.close()
    history, _observed = _build_gateway_agent_history(rows, inject_timestamps=True)
    return history


def _run_turn(agent, user_text, history, **kwargs):
    sent: list[dict] = []

    def _create(*args, **kw):
        sent.append(copy.deepcopy(kw))
        return _mock_response(content="ok")

    agent.client.chat.completions.create.side_effect = _create
    with patch.object(agent, "_save_trajectory"), patch.object(agent, "_cleanup_task_resources"):
        agent.run_conversation(user_text, conversation_history=history, **kwargs)
    return sent


def _seed_interrupted_turn(db_path, session_id, now):
    db = SessionDB(db_path=db_path)
    db.create_session(session_id, source="test")
    db.append_message(session_id, "user", "hello", timestamp=now - 300)
    db.append_message(session_id, "assistant", "hi", timestamp=now - 290)
    # The interrupted turn's row as state.db kept it: clean content, the sent bytes (timestamp +
    # text + memory context) on api_content, and no assistant reply after it.
    api, clean, ts = gateway_run._compose_inbound_user_turn(
        "no i dont see living room music on my iphone control panel", now - 12)
    db.append_message(session_id, "user", clean, timestamp=ts, api_content=api + "\n\n" + MEMORY)
    db.close()


def _message_violations(before, after):
    return [
        v for v in compare(fingerprint_request(before), fingerprint_request(after), turn_boundary=True)
        if v["segment"] == "messages"
    ]


def test_interrupted_turn_plus_continue_sends_one_byte_form_live_and_after_restore(tmp_path):
    db_path = tmp_path / "state.db"
    session_id = "interrupted-continue-fold"
    now = time.time()
    _seed_interrupted_turn(db_path, session_id, now)

    # Turn N: the live agent folds the stored row and the new "Continue" turn.
    agent = _make_agent()
    _attach_real_session_db(agent, db_path, session_id)
    # The model was last told it ran on another model: /model switched it, so a route note rides
    # this turn's first call on the (folded) tail row.
    from agent.route_identity import Known, RouteIdentity
    old = RouteIdentity("claude-opus-5-5", None)
    agent.model = "claude-fable-5-2"
    agent._route_known = Known(old, old)
    api_text, persist_text, persist_ts = gateway_run._compose_inbound_user_turn("Continue", now)
    sent_n = _run_turn(agent, api_text, _reload_replay(db_path, session_id),
                       persist_user_message=persist_text, persist_user_timestamp=persist_ts)

    # Turn N+1 on an agent rebuilt from state.db (the restore fold).
    rebuilt = _make_agent()
    _attach_real_session_db(rebuilt, db_path, session_id)
    api_text, persist_text, persist_ts = gateway_run._compose_inbound_user_turn("next", now + 60)
    sent_n1 = _run_turn(rebuilt, api_text, _reload_replay(db_path, session_id),
                        persist_user_message=persist_text, persist_user_timestamp=persist_ts)

    live = [m for m in sent_n[-1]["messages"] if m.get("role") == "user"][-1]
    restored = [m for m in sent_n1[0]["messages"] if m.get("role") == "user"][-2]
    assert live["content"].startswith("[Route note:")
    assert MEMORY in live["content"]
    assert restored["content"] == live["content"]
    assert _message_violations(sent_n[-1], sent_n1[0]) == []


def test_plain_text_pair_keeps_the_route_note_after_restore(tmp_path):
    """Timestamps off, no injected context: neither row needs a sidecar, so the restore fold takes
    the plain-text path. The note written on the head row must still lead the folded message
    (Prism 635b8b79d54d on #1120)."""
    ts_off = {"gateway": {"message_timestamps": {"enabled": False}}}
    db_path = tmp_path / "state.db"
    session_id = "interrupted-continue-fold-plain"
    now = time.time()
    db = SessionDB(db_path=db_path)
    db.create_session(session_id, source="test")
    db.append_message(session_id, "user", "hello", timestamp=now - 300)
    db.append_message(session_id, "assistant", "hi", timestamp=now - 290)
    db.append_message(session_id, "user", "Check the living room", timestamp=now - 12)
    db.close()

    def _replay():
        db = SessionDB(db_path=db_path)
        try:
            rows = db.get_messages_as_conversation(session_id, include_timestamp=True, repair_alternation=True)
        finally:
            db.close()
        return _build_gateway_agent_history(rows, inject_timestamps=False)[0]

    from agent.route_identity import Known, RouteIdentity
    with patch.object(gateway_run, "_load_gateway_config", return_value=ts_off):
        agent = _make_agent()
        _attach_real_session_db(agent, db_path, session_id)
        old = RouteIdentity("claude-opus-5-5", None)
        agent.model = "claude-fable-5-2"
        agent._route_known = Known(old, old)
        sent_n = _run_turn(agent, "Continue", _replay(), persist_user_message="Continue")

        rebuilt = _make_agent()
        _attach_real_session_db(rebuilt, db_path, session_id)
        sent_n1 = _run_turn(rebuilt, "next", _replay(), persist_user_message="next")

    live = [m for m in sent_n[-1]["messages"] if m.get("role") == "user"][-1]
    restored = [m for m in sent_n1[0]["messages"] if m.get("role") == "user"][-2]
    assert live["content"].startswith("[Route note:")
    assert restored["content"] == live["content"]
    assert _message_violations(sent_n[-1], sent_n1[0]) == []
