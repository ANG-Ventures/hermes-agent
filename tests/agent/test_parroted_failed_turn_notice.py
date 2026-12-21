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


def test_parroted_notice_is_retried_once_and_the_real_answer_is_delivered(env, caplog):
    make_agent, db, sid, _ = env
    _Handler.queue[:] = [FAILED_TURN_NOTICE, "Card t_x is blocked on review; nothing to do."]
    with caplog.at_level(logging.WARNING):
        result = make_agent().run_conversation(
            "[boomerang-wake] card t_x is blocked", conversation_history=list(_HISTORY), task_id="t1",
            persist_user_display_kind="boomerang_wake")
    assert result["final_response"] == "Card t_x is blocked on review; nothing to do."
    assert not result.get("failed")
    assert _untyped_notice_rows(db, sid) == []
    assert len(_Handler.captured) == 2
    retry_wire = json.dumps(_Handler.captured[1]["messages"])
    assert FAILED_TURN_NOTICE not in retry_wire  # neither the history row nor the parroted reply
    warnings = [r.getMessage() for r in caplog.records if "failed-turn notice" in r.getMessage()]
    assert len(warnings) == 1
    assert "session=sess-parrot" in warnings[0] and "model=kimi-k3.1-pro" in warnings[0]
    assert "trigger_display_kind=boomerang_wake" in warnings[0]
    # The withheld-reply scaffolding never reaches the stored transcript.
    assert all("[Hermes:" not in (m.get("content") or "") for m in db.get_messages(sid))


def test_parroted_twice_closes_the_turn_as_a_real_failed_turn(env):
    make_agent, db, sid, _ = env
    _Handler.queue[:] = [FAILED_TURN_NOTICE + "\n", FAILED_TURN_NOTICE]
    result = make_agent().run_conversation(
        "[kanban] triage notice", conversation_history=list(_HISTORY), task_id="t1")
    assert result.get("failed") is True and result.get("completed") is False
    assert result.get("failure_reason") == "invalid_response"
    assert FAILED_TURN_NOTICE not in (result.get("final_response") or "")
    assert len(_Handler.captured) == 2
    assert _untyped_notice_rows(db, sid) == []
    last = _assistant_rows(db, sid)[-1]
    assert last["display_kind"] == FAILED_TURN_DISPLAY_KIND and last["content"] == FAILED_TURN_NOTICE


@pytest.mark.parametrize("second", [
    "[Hermes: reply withheld; it only repeated a harness notice.]",
    "[Hermes: that reply was not delivered.]",
])
def test_copying_the_withheld_reply_pair_on_the_retry_still_fails_the_turn(env, second):
    """Prism 84030385eae0: the retry's own scaffolding is the next thing a parroting model copies."""
    make_agent, db, sid, _ = env
    _Handler.queue[:] = [FAILED_TURN_NOTICE, second]
    result = make_agent().run_conversation(
        "[kanban] triage notice", conversation_history=list(_HISTORY), task_id="t1")
    assert result.get("failed") is True and result.get("failure_reason") == "invalid_response"
    assert second not in (result.get("final_response") or "")
    assert len(_Handler.captured) == 2
    assert all(second not in (m.get("content") or "") for m in db.get_messages(sid))
    assert _assistant_rows(db, sid)[-1]["display_kind"] == FAILED_TURN_DISPLAY_KIND


def test_kill_switch_delivers_the_text_as_before(env):
    make_agent, db, sid, home = env
    Path(home, ".hermes", "config.yaml").write_text("agent:\n  refuse_parroted_failed_turn_notice: false\n")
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
