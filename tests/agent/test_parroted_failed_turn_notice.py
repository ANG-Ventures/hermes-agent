"""A healthy turn whose whole answer is a failed-turn notice is not delivered (t_f9acc071).

2026-12-21 (session 20261008_184838_dbe0955f): two machine wakes each got one successful call
(finish_reason=stop) whose text was FAILED_TURN_NOTICE word for word. The rows had no
display_kind (the model wrote them), so both wakes read as handled. These drive the real loop
against an in-process mock provider and read the real SessionDB.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from agent.turn_failure_copy import FAILED_TURN_DISPLAY_KIND, FAILED_TURN_NOTICE, PARTIAL_FAILED_TURN_NOTICE
from hermes_state import SessionDB


class _Handler(BaseHTTPRequestHandler):
    captured: list = []
    queue: list = []

    def do_POST(self):  # noqa: N802
        req = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))).decode())
        text = "DONE"
        if "messages" in req:
            type(self).captured.append(req)
            if type(self).queue:
                text = type(self).queue.pop(0)
        body = json.dumps({
            "id": "m", "choices": [{"index": 0, "message": {"role": "assistant", "content": text},
                                    "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 32, "total_tokens": 42},
        }).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a, **kw):
        pass


@pytest.fixture()
def env(monkeypatch):
    _Handler.captured, _Handler.queue = [], []
    srv = HTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    home = tempfile.mkdtemp(prefix="hermes_parrot_")
    os.makedirs(os.path.join(home, ".hermes"))
    monkeypatch.setenv("HERMES_HOME", os.path.join(home, ".hermes"))
    monkeypatch.setattr("agent.title_generator._auto_title_enabled", lambda: False)
    from run_agent import AIAgent

    db = SessionDB(db_path=Path(home) / "state.db")
    sid = "sess-parrot"

    def make_agent():
        agent = AIAgent(
            api_key="k", base_url=f"http://127.0.0.1:{srv.server_address[1]}/v1", provider="openai-compat",
            model="kimi-k3.1-pro", max_iterations=10, enabled_toolsets=[], quiet_mode=True,
            skip_context_files=True, skip_memory=True, save_trajectories=False, platform="cli",
            session_db=db, session_id=sid,
        )
        agent.valid_tool_names = set()
        agent._disable_streaming = True
        return agent

    try:
        yield make_agent, db, sid, home
    finally:
        srv.shutdown()
        db.close()
        shutil.rmtree(home, ignore_errors=True)


_HISTORY = [
    {"role": "user", "content": "deploy"},
    {"role": "assistant", "content": FAILED_TURN_NOTICE, "display_kind": FAILED_TURN_DISPLAY_KIND},
]


def _assistant_rows(db, sid):
    return [m for m in db.get_messages(sid) if m.get("role") == "assistant"]


def _untyped_notice_rows(db, sid):
    return [m for m in _assistant_rows(db, sid)
            if (m.get("content") or "").strip() in (FAILED_TURN_NOTICE, PARTIAL_FAILED_TURN_NOTICE)
            and m.get("display_kind") != FAILED_TURN_DISPLAY_KIND]


@pytest.mark.parametrize("reply", [FAILED_TURN_NOTICE, FAILED_TURN_NOTICE + "\n", PARTIAL_FAILED_TURN_NOTICE])
def test_first_parroted_reply_closes_the_turn_as_a_typed_failure(env, caplog, reply):
    """No retry (operator ruling 2026-12-21 04:40): the first parroted reply fails the turn typed."""
    make_agent, db, sid, _ = env
    _Handler.queue[:] = [reply, "a second call must not happen"]
    with caplog.at_level(logging.WARNING):
        result = make_agent().run_conversation(
            "[boomerang-wake] card t_x is blocked", conversation_history=list(_HISTORY), task_id="t1",
            persist_user_display_kind="boomerang_wake")
    assert len(_Handler.captured) == 1
    assert result.get("failed") is True and result.get("completed") is False
    assert result.get("failure_reason") == "invalid_response"
    assert reply.strip() not in (result.get("final_response") or "")  # nothing to send to the platform
    assert _untyped_notice_rows(db, sid) == []
    last = _assistant_rows(db, sid)[-1]
    assert last["display_kind"] == FAILED_TURN_DISPLAY_KIND
    assert last["content"] in (FAILED_TURN_NOTICE, PARTIAL_FAILED_TURN_NOTICE)
    warnings = [r.getMessage() for r in caplog.records if "failed-turn notice" in r.getMessage()]
    assert len(warnings) == 1
    assert "session=sess-parrot" in warnings[0] and "model=kimi-k3.1-pro" in warnings[0]
    assert "trigger_display_kind=boomerang_wake" in warnings[0]


def test_parroted_wire_marker_also_fails_the_turn(env):
    from agent.turn_failure_copy import FAILED_TURN_WIRE_MARKER

    make_agent, db, sid, _ = env
    _Handler.queue[:] = [FAILED_TURN_WIRE_MARKER]
    result = make_agent().run_conversation("[kanban] triage notice", conversation_history=list(_HISTORY), task_id="t1")
    assert result.get("failed") is True and result.get("failure_reason") == "invalid_response"
    assert all(FAILED_TURN_WIRE_MARKER not in (m.get("content") or "") for m in db.get_messages(sid))


def test_kill_switch_delivers_the_text_as_before(env):
    make_agent, db, sid, home = env
    Path(home, ".hermes", "config.yaml").write_text("agent:\n  withhold_failed_turn_notices: false\n")
    _Handler.queue[:] = [FAILED_TURN_NOTICE]
    result = make_agent().run_conversation("hello", conversation_history=list(_HISTORY), task_id="t1")
    assert result["final_response"] == FAILED_TURN_NOTICE
    assert len(_Handler.captured) == 1


def test_a_reply_that_quotes_the_notice_is_delivered(env):
    make_agent, db, sid, _ = env
    text = f"The earlier turn failed; the bot said: {FAILED_TURN_NOTICE}"
    _Handler.queue[:] = [text]
    result = make_agent().run_conversation("why?", conversation_history=list(_HISTORY), task_id="t1")
    assert result["final_response"] == text and len(_Handler.captured) == 1
