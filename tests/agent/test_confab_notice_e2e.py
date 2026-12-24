"""End-to-end consumer tests for the out-of-band confab notice.

These drive the real agent loop against an in-process mock provider that
returns a v1 ``hermes_confab_notice`` on the response envelope, in BOTH the
streaming (final usage chunk) and non-streaming (top-level completion) shapes
the spec defines.

The load-bearing assertions:

* the user is told, once, on the current turn (``_emit_status`` → CLI + gateway);
* the assistant row in ``state.db`` carries ``display_kind`` +
  ``display_metadata`` — the durable triage record;
* the NEXT provider request body contains neither presentation field nor any
  notice text anywhere in ``messages[]`` (asserted on the captured wire bytes,
  not on internal state);
* with today's bridge — in-band marker, no extension field — nothing changes.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from agent.confab_notice import (
    CONFAB_NOTICE_DISPLAY_KIND,
    CONFAB_NOTICE_FIELD,
    CONFAB_NOTICE_KEY,
    is_metadata_only_tool_notice,
)
from hermes_state import SessionDB


def _sans_archive_paths(content):
    """The builtin summary lists the archived tool outputs by file path, and each arm archives its own files."""
    return re.sub(r"\S*/pruned/\S+", "<archive>", content) if isinstance(content, str) else content

VALID_NOTICE = {
    "version": 1,
    "kind": "scaffold_confab_removed",
    "request_id": "3b264082",
    "scope": "visible",
    "grammar": "inbound",
}


class _NoticeHandler(BaseHTTPRequestHandler):
    captured_requests: list = []
    response_queue: list = []

    def do_POST(self):  # noqa: N802 (http.server API)
        length = int(self.headers.get("Content-Length", 0))
        req = json.loads(self.rfile.read(length).decode())
        type(self).captured_requests.append(req)
        is_stream = req.get("stream") is True
        # The model context-length probe also POSTs here; only a real
        # chat-completions payload may consume a queued scripted response.
        if "messages" in req and type(self).response_queue:
            scripted = type(self).response_queue.pop(0)
            text, notice = scripted[:2]
            finish = scripted[2] if len(scripted) > 2 else "stop"
        else:
            text, notice = "DONE", None
            finish = "stop"

        if is_stream:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            chunks = [
                {"id": "m", "choices": [{"index": 0, "delta": {"role": "assistant", "content": ""}, "finish_reason": None}]},
                {"id": "m", "choices": [{"index": 0, "delta": {"content": text}, "finish_reason": None}]},
                {"id": "m", "choices": [{"index": 0, "delta": {}, "finish_reason": finish}]},
            ]
            # Per the contract the extension rides the FINAL usage chunk
            # (choices: []), never a content delta.
            usage_chunk = {
                "id": "m",
                "choices": [],
                "usage": {"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12},
            }
            if notice is not None:
                usage_chunk[CONFAB_NOTICE_FIELD] = notice
            chunks.append(usage_chunk)
            for c in chunks:
                self.wfile.write(f"data: {json.dumps(c)}\n\n".encode())
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()
        else:
            resp = {
                "id": "m",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": text},
                        "finish_reason": finish,
                    }
                ],
                "usage": {"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12},
            }
            if notice is not None:
                resp[CONFAB_NOTICE_FIELD] = notice
            body = json.dumps(resp).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    def log_message(self, *a, **kw):
        pass


@pytest.fixture()
def notice_env(monkeypatch):
    """Mock provider + isolated HERMES_HOME + shared SessionDB.

    Yields ``(make_agent, handler, db, sid)``; ``make_agent(stream=...)``
    builds a fresh AIAgent bound to the shared store so a second call models
    turn N+1 replaying history.
    """
    _NoticeHandler.captured_requests = []
    _NoticeHandler.response_queue = []
    srv = HTTPServer(("127.0.0.1", 0), _NoticeHandler)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    test_home = tempfile.mkdtemp(prefix="hermes_confab_")
    os.makedirs(os.path.join(test_home, ".hermes"))
    prev_home = os.environ.get("HERMES_HOME")
    os.environ["HERMES_HOME"] = os.path.join(test_home, ".hermes")

    from run_agent import AIAgent

    monkeypatch.setattr("agent.title_generator._auto_title_enabled", lambda: False)

    db = SessionDB(db_path=Path(test_home) / "state.db")
    sid = "sess-confab"
    statuses: list = []

    def make_agent(stream: bool = False):
        agent = AIAgent(
            api_key="test-key",
            base_url=f"http://127.0.0.1:{port}/v1",
            provider="openai-compat",
            model="test-model",
            max_iterations=10,
            enabled_toolsets=[],
            quiet_mode=True,
            skip_context_files=True,
            skip_memory=True,
            save_trajectories=False,
            platform="cli",
            session_db=db,
            session_id=sid,
        )
        agent.valid_tool_names = set()
        agent._disable_streaming = not stream
        # Gateway leg of _emit_status — what Discord/Telegram receive.
        agent.status_callback = lambda kind, message: statuses.append((kind, message))
        return agent

    try:
        yield make_agent, _NoticeHandler, db, sid, statuses
    finally:
        srv.shutdown()
        db.close()
        shutil.rmtree(test_home, ignore_errors=True)
        if prev_home is None:
            os.environ.pop("HERMES_HOME", None)
        else:
            os.environ["HERMES_HOME"] = prev_home


def _arm_builtin_compressor(cc, threshold: int) -> None:
    """Point the built-in compressor at ``threshold`` AND anchor it on a real provider reading.

    Upstream 0f4587e336f: every compaction gate asks real usage first, so a rough estimate over
    threshold on a compressor that has never seen a provider ``prompt_tokens`` reading DEFERS one
    request (``should_defer_preflight_to_real_usage``). These fixtures build a fresh agent per
    turn and the mock provider reports ``prompt_tokens: 10`` forever, so a cold compressor would
    never anchor and preflight compaction could never fire. Model turn N+1 of a live session
    instead: the prior response already priced the transcript at the threshold.
    """
    cc.threshold_tokens = threshold
    cc.last_real_prompt_tokens = threshold


def _chat_requests(handler) -> list:
    return [r for r in handler.captured_requests if "messages" in r]


def _lifecycle_texts(statuses) -> list:
    return [m for kind, m in statuses if kind == "lifecycle"]


def _confab_statuses(statuses) -> list:
    return [m for m in _lifecycle_texts(statuses) if "onfabulation" in m]


@pytest.mark.parametrize("stream", [False, True], ids=["non_stream", "stream"])
class TestConfabNoticeEndToEnd:
    @pytest.mark.parametrize("metadata", [
        {CONFAB_NOTICE_KEY: {**VALID_NOTICE, "kind": "tool_call_as_text"}},
        {CONFAB_NOTICE_KEY: {**VALID_NOTICE, "kind": "tool_call_as_text", "version": 99}},
    ])
    def test_tagged_system_content_is_not_lost_on_replay(self, notice_env, stream, metadata):
        make_agent, handler, db, sid, statuses = notice_env
        sentinel = "QA-REPLAY-SYSTEM-CONTENT-ALLOWED"
        history = [{
            "role": "system", "content": sentinel,
            "display_kind": CONFAB_NOTICE_DISPLAY_KIND,
            "display_metadata": metadata,
        }]
        handler.response_queue.append(("Done.", None))
        make_agent(stream=stream).run_conversation("hello", conversation_history=history, task_id="t1")
        assert sentinel in json.dumps(_chat_requests(handler)[0]["messages"])

    def test_valid_empty_tool_event_is_not_replayed(self, notice_env, stream):
        make_agent, handler, db, sid, statuses = notice_env
        history = [{
            "role": "system", "content": "", "display_kind": CONFAB_NOTICE_DISPLAY_KIND,
            "display_metadata": {CONFAB_NOTICE_KEY: {**VALID_NOTICE, "kind": "tool_call_as_text"}},
        }]
        handler.response_queue.append(("Done.", None))
        make_agent(stream=stream).run_conversation("hello", conversation_history=history, task_id="t1")
        assert not any(m.get("role") == "system" and m.get("content") == ""
                       for m in _chat_requests(handler)[0]["messages"])

    def test_db_reloaded_tool_event_is_not_sent_in_iteration_summary(self, notice_env, stream):
        make_agent, handler, db, sid, statuses = notice_env
        notice = {**VALID_NOTICE, "kind": "tool_call_as_text", "request_id": "summary-event"}
        handler.response_queue.extend([("", notice), ("One.", None)])
        assert make_agent(stream=stream).run_conversation(
            "hello", conversation_history=[], task_id="t1"
        )["final_response"] == "One."

        history = db.get_messages_as_conversation(sid)
        assert len([m for m in history if m.get("display_kind") == CONFAB_NOTICE_DISPLAY_KIND]) == 1
        handler.captured_requests = []
        handler.response_queue.extend([("Trying.", None, "tool_calls"), ("Summary.", None)])
        agent = make_agent(stream=stream)
        agent.max_iterations = 1
        assert agent.run_conversation(
            "again", conversation_history=history, task_id="t2"
        )["final_response"] == "Summary."

        requests = _chat_requests(handler)
        assert len(requests) == 2
        summary_messages = requests[-1]["messages"]
        assert sum(m.get("role") == "system" for m in summary_messages) == 1
        assert not any(m.get("role") == "system" and not m.get("content") for m in summary_messages)
        assert all("display_kind" not in m and "display_metadata" not in m for m in summary_messages)
        assert notice["request_id"] not in json.dumps(summary_messages)

    def test_contentful_tagged_system_reaches_iteration_summary(self, notice_env, stream):
        make_agent, handler, db, sid, statuses = notice_env
        sentinel = "CONTENTFUL-TAGGED-SYSTEM-SUMMARY"
        history = [{"role": "system", "content": sentinel,
                    "display_kind": CONFAB_NOTICE_DISPLAY_KIND,
                    "display_metadata": {CONFAB_NOTICE_KEY: {**VALID_NOTICE, "kind": "tool_call_as_text"}}}]
        handler.response_queue.extend([("Trying.", None, "tool_calls"), ("Summary.", None)])
        agent = make_agent(stream=stream)
        agent.max_iterations = 1
        agent.run_conversation("again", conversation_history=history, task_id="summary-content")
        assert sentinel in json.dumps(_chat_requests(handler)[-1]["messages"])

    @pytest.mark.parametrize("engine", ["builtin", "lcm"])
    @pytest.mark.parametrize("index", [0, 1])
    def test_compaction_keeps_tool_event_ephemeral(self, notice_env, stream, engine, index, tmp_path):
        from agent.transports.anthropic import AnthropicTransport

        make_agent, handler, db, sid, statuses = notice_env
        handler.response_queue.extend([
            ("", {**VALID_NOTICE, "kind": "tool_call_as_text"}), ("First.", None)
        ])
        assert make_agent(stream=stream).run_conversation(
            "first", conversation_history=[], task_id="writer"
        )["final_response"] == "First."
        event = next(m for m in db.get_messages_as_conversation(sid)
                     if is_metadata_only_tool_notice(m))
        handler.captured_requests = []
        turns = [{"role": "user" if i % 2 == 0 else "assistant",
                  "content": f"turn {i} " + " ".join(f"w{i}x{j}" for j in range(900))}
                 for i in range(40)]
        history = turns.copy()
        history.insert(index, event)
        agent = make_agent(stream=stream)
        agent.ephemeral_system_prompt = "REAL-PROMPT-ANCHOR"
        agent.compression_enabled = True
        if engine == "lcm":
            from plugins.context_engine.lcm.config import LCMConfig
            from plugins.context_engine.lcm.engine import LCMEngine
            config = LCMConfig(database_path=str(tmp_path / "lcm.db"), fresh_tail_count=1,
                               leaf_chunk_tokens=1, context_threshold=0.01)
            cc = LCMEngine(config=config, hermes_home=str(tmp_path))
            cc.update_model("test-model", 200_000, provider="unit-test")
            cc.on_session_start(sid, hermes_home=str(tmp_path), model="test-model",
                                provider="unit-test", context_length=200_000, platform="pytest")
            agent.context_compressor = cc
        else:
            cc = agent.context_compressor
            _arm_builtin_compressor(cc, 2000)
        resp = MagicMock()
        resp.choices = [MagicMock()]
        resp.choices[0].message.content = "compacted summary"
        resp.usage = None
        handler.response_queue.append(("Done.", None))
        with patch("agent.auxiliary_client.call_llm", return_value=resp):
            result = agent.run_conversation("next", conversation_history=history, task_id="compact")
        assert len(result["messages"]) < len(history), "compaction did not shorten history"
        wire = _chat_requests(handler)[-1]["messages"]
        assert sum(m.get("role") == "system" for m in wire) == 1
        assert "REAL-PROMPT-ANCHOR" in json.dumps(AnthropicTransport().build_kwargs(
            model="claude-opus-4-6", messages=wire, tools=None, max_tokens=1024,
            reasoning_config=None).get("system"))
        assert any(is_metadata_only_tool_notice(m) for m in result["messages"])
        persisted = [r for session in {sid, agent.session_id}
                     for r in db.get_messages(session) if r.get("display_kind") == CONFAB_NOTICE_DISPLAY_KIND]
        assert persisted and all(is_metadata_only_tool_notice(r) for r in persisted)

    def _check_compaction_event_does_not_split_parallel_tool_results(self, notice_env, stream, engine, event_position, fallback, tmp_path):
        make_agent, handler, db, sid, _ = notice_env
        handler.response_queue.extend([
            ("", {**VALID_NOTICE, "kind": "tool_call_as_text"}), ("First.", None)
        ])
        make_agent(stream=stream).run_conversation("first", conversation_history=[], task_id="writer")
        event = next(m for m in db.get_messages_as_conversation(sid)
                     if is_metadata_only_tool_notice(m))
        big = " ".join(f"w{j}" for j in range(700))
        history = [{"role": "user", "content": f"lead {big}"},
                   {"role": "assistant", "content": f"lead reply {big}"}]
        for i in range(8):
            calls = [{"id": f"call_{i}_{k}", "type": "function",
                      "function": {"name": "read_file", "arguments": "{}"}} for k in range(2)]
            history.extend([
                {"role": "user", "content": f"u{i} {big}"},
                {"role": "assistant", "content": "", "tool_calls": calls},
                *({"role": "tool", "tool_call_id": call["id"],
                   "content": f"result {call['id']} {big}"} for call in calls),
                {"role": "assistant", "content": "Done."},
            ])
        for i in range(4):
            history.extend([{"role": "user", "content": f"short question {i}"},
                            {"role": "assistant", "content": "Done."}])

        def run(arm):
            arm_sid = f"tool-group-{engine}-{arm}-{stream}"
            rows = json.loads(json.dumps(history))
            if arm == "event":
                rows.insert(event_position, dict(event))  # writer's user -> event -> assistant position
            agent = make_agent(stream=stream)
            agent.session_id = arm_sid
            agent.compression_enabled = True
            if engine == "lcm":
                from plugins.context_engine.lcm.config import LCMConfig
                from plugins.context_engine.lcm.engine import LCMEngine
                cc = LCMEngine(config=LCMConfig(
                    database_path=str(tmp_path / f"{arm}.db"), fresh_tail_count=8,
                    leaf_chunk_tokens=1, context_threshold=0.01), hermes_home=str(tmp_path))
                cc.update_model("test-model", 200_000, provider="unit-test")
                cc.on_session_start(arm_sid, hermes_home=str(tmp_path), model="test-model",
                                    provider="unit-test", context_length=200_000, platform="pytest")
                agent.context_compressor = cc
            else:
                _arm_builtin_compressor(agent.context_compressor, 2000)
                agent.context_compressor._generate_summary = lambda *a, **kw: "compacted summary"
            calls = []
            if fallback:
                compress = agent.context_compressor.compress
                def strict_engine(input_rows, **kwargs):
                    calls.append((input_rows, kwargs))
                    if "force" in kwargs:
                        raise TypeError("legacy engine does not accept force")
                    return compress(input_rows, **kwargs)
                agent.context_compressor.compress = strict_engine
            response = MagicMock()
            response.choices = [MagicMock()]
            response.choices[0].message.content = "compacted summary"
            response.usage = None
            handler.captured_requests = []
            handler.response_queue[:] = [("Done.", None)]
            with patch("agent.auxiliary_client.call_llm", return_value=response):
                result = agent.run_conversation("next question", conversation_history=rows,
                                                task_id=f"compact-{arm}")
            assert agent.context_compressor.compression_count > 0, "compression did not fire"
            if fallback:
                assert any("force" in kwargs for _, kwargs in calls)
                assert any(set(kwargs) == {"current_tokens"} for _, kwargs in calls)
                assert all(not any(is_metadata_only_tool_notice(m) for m in input_rows)
                           for input_rows, _ in calls)
            wire1 = _chat_requests(handler)[-1]["messages"]
            stored = db.get_messages_as_conversation(agent.session_id)
            handler.captured_requests = []
            handler.response_queue[:] = [("Second.", None)]
            resumed = make_agent(stream=stream)
            resumed.session_id = agent.session_id
            resumed.compression_enabled = False
            resumed.run_conversation("follow up", conversation_history=stored,
                                     task_id=f"resume-{arm}")
            wire2 = _chat_requests(handler)[-1]["messages"]
            return wire1, wire2, stored

        control1, control2, control_rows = run("control")
        event1, event2, event_rows = run("event")
        def ids(rows):
            return ([tc["id"] for m in rows for tc in m.get("tool_calls", [])],
                    [m["tool_call_id"] for m in rows if m.get("role") == "tool"])
        assert ids(event1) == ids(control1)
        assert ids(event2) == ids(control2)
        assert ids([m for m in event_rows if not is_metadata_only_tool_notice(m)]) == ids(control_rows)
        def transcript(rows):
            return [(m.get("role"), _sans_archive_paths(m.get("content")), m.get("tool_calls"), m.get("tool_call_id"))
                    for m in rows if not is_metadata_only_tool_notice(m)]
        assert transcript(event_rows) == transcript(control_rows)
        assert transcript(event1) == transcript(control1)
        assert transcript(event2) == transcript(control2)
        assert sum(is_metadata_only_tool_notice(m) for m in event_rows) == 1
        event_idx = next(i for i, m in enumerate(event_rows) if is_metadata_only_tool_notice(m))
        assert not (event_rows[event_idx - 1].get("role") == "tool"
                    and event_rows[event_idx + 1].get("role") == "tool")
        successor = history[event_position]
        if successor.get("tool_calls"):
            matches = [i for i, m in enumerate(event_rows)
                       if m.get("tool_calls") == successor["tool_calls"]]
            if matches:
                assert event_idx < matches[0], "event moved after its original successor"
        elif successor.get("content") == "Done.":
            # All final answers have identical text. Match this successor's
            # occurrence from the END, not the first content-equal twin.
            rank = sum(m.get("role") == "assistant" and m.get("content") == "Done."
                       for m in history[event_position:])
            matches = [i for i, m in enumerate(event_rows)
                       if m.get("role") == "assistant" and m.get("content") == "Done."]
            if event_position == 47:
                assert len(matches) >= rank + 2, "duplicate predecessors and successor must survive"
            if len(matches) >= rank:
                assert event_idx < matches[-rank], "event moved after its own text successor"
            predecessor = history[event_position - 1]
            positions = [i for i, m in enumerate(event_rows)
                         if m.get("role") == predecessor["role"] and
                         (m.get("tool_call_id") == predecessor.get("tool_call_id")
                          if predecessor.get("role") == "tool"
                          else m.get("content") == predecessor.get("content"))]
            if event_position == 47:
                assert positions, "original predecessor must survive compression"
                assert event_idx == positions[-1] + 1, "event must follow its own user turn"
                assert event_rows[event_idx + 1].get("content") == "Done."
                assert event_rows[event_idx + 2].get("content") == "short question 3"
            if positions:
                assert positions[-1] < event_idx, "event moved before its original predecessor"

    def _check_compaction_event_stays_between_original_neighbours_with_head_twins(
        self, notice_env, stream, engine, event_position, tmp_path
    ):
        make_agent, handler, db, sid, _ = notice_env
        handler.response_queue[:] = [
            ("", {**VALID_NOTICE, "kind": "tool_call_as_text"}), ("First.", None)
        ]
        make_agent(stream=stream).run_conversation("first", conversation_history=[], task_id="writer")
        event = next(m for m in db.get_messages_as_conversation(sid)
                     if is_metadata_only_tool_notice(m))
        big = " ".join(f"w{j}" for j in range(700))
        history: list[dict] = [{"role": "user", "content": "start"},
                               {"role": "assistant", "content": "Done."}]
        for i in range(8):
            call_id = f"call_headtwin_{i}"
            history.extend([
                {"role": "user", "content": f"u{i} {big}"},
                {"role": "assistant", "content": "", "tool_calls": [
                    {"id": call_id, "type": "function",
                     "function": {"name": "read_file", "arguments": "{}"}}]},
                {"role": "tool", "tool_call_id": call_id, "content": f"result {call_id} {big}"},
                {"role": "assistant", "content": "Done."},
            ])

        def run(arm):
            rows = json.loads(json.dumps(history))
            if arm == "event":
                rows.insert(event_position, dict(event))
            agent = make_agent(stream=stream)
            agent.session_id = f"headtwin-{engine}-{event_position}-{arm}"
            agent.compression_enabled = True
            if engine == "lcm":
                from plugins.context_engine.lcm.config import LCMConfig
                from plugins.context_engine.lcm.engine import LCMEngine
                cc = LCMEngine(config=LCMConfig(
                    database_path=str(tmp_path / f"{arm}.db"), fresh_tail_count=8,
                    leaf_chunk_tokens=1, context_threshold=0.01), hermes_home=str(tmp_path))
                cc.update_model("test-model", 200_000, provider="unit-test")
                cc.on_session_start(agent.session_id, hermes_home=str(tmp_path), model="test-model",
                                    provider="unit-test", context_length=200_000, platform="pytest")
                agent.context_compressor = cc
            else:
                _arm_builtin_compressor(agent.context_compressor, 8000)
                agent.context_compressor._generate_summary = lambda *a, **kw: "compacted summary"
            response = MagicMock()
            response.choices = [MagicMock()]
            response.choices[0].message.content = "compacted summary"
            response.usage = None
            handler.captured_requests = []
            handler.response_queue[:] = [("Done.", None)]
            with patch("agent.auxiliary_client.call_llm", return_value=response):
                agent.run_conversation("next question", conversation_history=rows, task_id="compact")
            assert agent.context_compressor.compression_count > 0
            wire1 = _chat_requests(handler)[-1]["messages"]
            stored = db.get_messages_as_conversation(agent.session_id)
            handler.captured_requests = []
            handler.response_queue[:] = [("Second.", None)]
            resumed = make_agent(stream=stream)
            resumed.session_id = agent.session_id
            resumed.compression_enabled = False
            resumed.run_conversation("follow up", conversation_history=stored, task_id="resume")
            return wire1, _chat_requests(handler)[-1]["messages"], stored

        control1, control2, control_rows = run("control")
        event1, event2, event_rows = run("event")
        def projection(rows):
            return [(m.get("role"), _sans_archive_paths(m.get("content")), m.get("tool_calls"), m.get("tool_call_id"))
                    for m in rows if not is_metadata_only_tool_notice(m)]
        assert projection(event1) == projection(control1)
        assert projection(event2) == projection(control2)
        assert projection(event_rows) == projection(control_rows)
        event_indices = [i for i, m in enumerate(event_rows) if is_metadata_only_tool_notice(m)]
        assert len(event_indices) == 1
        index = event_indices[0]
        summary = next(i for i, m in enumerate(event_rows)
                       if "compacted summary" in str(m.get("content")))
        # A tail that opens on an assistant tool call carries the summary in that same row: an event
        # from the dropped middle then sits right before the row, after the whole protected head.
        past_head = index > summary or (index == summary - 1 and bool(event_rows[summary].get("tool_calls")))
        if event_position == 1:
            if any(m.get("content") == "start" for m in control_rows):
                assert index == 1, "head event moved behind its original successor"
                assert event_rows[index - 1]["content"] == "start"
                assert event_rows[index + 1]["content"] == "Done."
            else:
                assert past_head, "event with no surviving head neighbour entered the head"
        elif event_position in (3, 7):
            assert past_head, "dropped-middle event moved into the protected head"
        else:
            predecessor = history[event_position - 1]["content"]
            successor = history[event_position]["content"]
            if any(m.get("content") == predecessor for m in control_rows):
                assert event_rows[index - 1]["content"] == predecessor
                assert event_rows[index + 1]["content"] == successor
            else:
                assert past_head, "event from the dropped middle entered protected head"

    # Called by the small per-layout/engine test files: each completes within
    # CI's five-minute per-file ceiling, while retaining every position.
    def _check_rewritten_kept_rows_preserve_notice_timeline(
        self, notice_env, stream, engine, layout, event_position, tmp_path
    ):
        make_agent, handler, db, sid, _ = notice_env
        handler.response_queue[:] = [
            ("", {**VALID_NOTICE, "kind": "tool_call_as_text"}), ("First.", None)
        ]
        make_agent(stream=stream).run_conversation("first", conversation_history=[], task_id="writer")
        event = next(m for m in db.get_messages_as_conversation(sid)
                     if is_metadata_only_tool_notice(m))
        big = " ".join(f"w{j}" for j in range(700))
        history = []
        for i in range(8):
            call_id = f"call_{layout}_{i}"
            user_content = f"u{i} {big}"
            if layout == "image" and i in (5, 7):
                user_content = [{"type": "text", "text": user_content},
                                {"type": "image_url", "image_url": {
                                    "url": "data:image/png;base64," + "iVBORw0KGgo" * 40}}]
            arguments = {"path": f"/tmp/{call_id}"}
            if layout == "bigargs":
                arguments["content"] = "x" * 2400
            history.extend([
                {"role": "user", "content": user_content},
                {"role": "assistant", "content": "", "tool_calls": [
                    {"id": call_id, "type": "function", "function": {
                        "name": "write_file" if layout == "bigargs" else "read_file",
                        "arguments": json.dumps(arguments)}}]},
                {"role": "tool", "tool_call_id": call_id, "content": f"result {call_id} {big}"},
                {"role": "assistant", "content": "Done." if layout == "twins" else f"a{i} {big}"},
            ])
        if layout == "merge":
            history[:0] = [{"role": "user", "content": "leading question"},
                           {"role": "assistant", "content": "leading answer"}]
            event_position += 2
        for index, row in enumerate(history):
            row["_qa_id"] = index  # independent of the compressor's placement mechanism
        history.insert(event_position, dict(event))
        agent = make_agent(stream=stream)
        agent.session_id = f"rewrite-{layout}-{engine}-{event_position}-{stream}"
        agent.compression_enabled = True
        if engine == "lcm":
            from plugins.context_engine.lcm.config import LCMConfig
            from plugins.context_engine.lcm.engine import LCMEngine
            # The 0.01 threshold (2,000 tokens) only forces a compaction; the
            # 8-row tail alone is over it, so #882's shrink would cut it to 4
            # and leave too few kept rows for the ordering check below.
            cc = LCMEngine(config=LCMConfig(
                database_path=str(tmp_path / "lcm.db"), fresh_tail_count=8,
                leaf_chunk_tokens=1, context_threshold=0.01,
                fresh_tail_shrink_over_threshold=False), hermes_home=str(tmp_path))
            cc.update_model("test-model", 200_000, provider="unit-test")
            cc.on_session_start(agent.session_id, hermes_home=str(tmp_path), model="test-model",
                                provider="unit-test", context_length=200_000, platform="pytest")
            agent.context_compressor = cc
        else:
            _arm_builtin_compressor(agent.context_compressor, 2000)
            agent.context_compressor._generate_summary = lambda *a, **kw: "compacted summary"
        compress = agent.context_compressor.compress
        def one_compaction(*args, **kwargs):
            result = compress(*args, **kwargs)
            agent.context_compressor.threshold_tokens = 1_000_000
            return result
        agent.context_compressor.compress = one_compaction
        handler.captured_requests = []
        handler.response_queue[:] = [("Done.", None)]
        response = MagicMock()
        response.choices = [MagicMock()]
        response.choices[0].message.content = "compacted summary"
        response.usage = None
        with patch("agent.auxiliary_client.call_llm", return_value=response):
            result = agent.run_conversation("next", conversation_history=history, task_id="compact")
        assert agent.context_compressor.compression_count > 0
        rows = result["messages"]
        event_index = next(i for i, row in enumerate(rows)
                           if is_metadata_only_tool_notice(row))
        assert sum(isinstance(row.get("_qa_id"), int) for row in rows) > 5
        if 0 < event_index < len(rows) - 1 and rows[event_index + 1].get("role") == "tool":
            assert not (rows[event_index - 1].get("role") == "tool" or
                        rows[event_index - 1].get("tool_calls")), "event split a tool group"
        if engine == "builtin":
            assert all("_src_idx" not in row for row in rows)
            assert all("_src_idx" not in row for row in db.get_messages_as_conversation(
                agent.session_id))
            assert all("_src_idx" not in row for request in _chat_requests(handler)
                       for row in request["messages"])
        for i, row in enumerate(rows):
            source_index = row.get("_qa_id")
            if isinstance(source_index, int):
                assert (source_index < event_position) == (i < event_index), (
                    engine, event_position, source_index, i, event_index)
        stored = db.get_messages_as_conversation(agent.session_id)
        stored_event_at = next(i for i, row in enumerate(stored)
                               if is_metadata_only_tool_notice(row))
        assert sum(is_metadata_only_tool_notice(row) for row in stored) == 1
        assert stored_event_at == event_index, "persistence moved the event in the timeline"
        first_wire = _chat_requests(handler)[-1]["messages"]
        handler.captured_requests = []
        handler.response_queue[:] = [("Second.", None)]
        resumed = make_agent(stream=stream)
        resumed.session_id = agent.session_id
        resumed.compression_enabled = False
        resumed.run_conversation("follow up", conversation_history=db.get_messages_as_conversation(
            agent.session_id), task_id="resume")
        second_wire = _chat_requests(handler)[-1]["messages"]
        assert all(not is_metadata_only_tool_notice(m) for m in second_wire)
        assert [call["id"] for row in first_wire for call in row.get("tool_calls", [])] == [
            call["id"] for row in second_wire for call in row.get("tool_calls", [])]

    def test_contentful_tagged_system_is_not_stripped_before_compression(self, notice_env, stream):
        make_agent, handler, db, sid, _ = notice_env
        tagged = {"role": "system", "content": "CONTENTFUL-COMPRESS-ANCHOR",
                  "display_kind": CONFAB_NOTICE_DISPLAY_KIND,
                  "display_metadata": {CONFAB_NOTICE_KEY: {**VALID_NOTICE, "kind": "tool_call_as_text"}}}
        rows = [tagged]
        for i in range(40):
            rows.append({"role": "user" if i % 2 == 0 else "assistant",
                         "content": f"turn {i} " + " ".join(f"w{j}" for j in range(900))})
        agent = make_agent(stream=stream)
        agent.compression_enabled = True
        _arm_builtin_compressor(agent.context_compressor, 2000)
        agent.context_compressor._generate_summary = lambda *a, **kw: "compacted summary"
        compress = agent.context_compressor.compress
        seen = []
        def inspect_engine(input_rows, **kwargs):
            seen.append(input_rows)
            return compress(input_rows, **kwargs)
        agent.context_compressor.compress = inspect_engine
        handler.response_queue.append(("Done.", None))
        agent.run_conversation("next", conversation_history=rows, task_id="contentful-compress")
        assert seen and any(tagged in attempt for attempt in seen)

    def test_compaction_notice_backs_off_from_surviving_parallel_tool_run(self, notice_env, stream):
        make_agent, handler, db, sid, _ = notice_env
        handler.response_queue[:] = [
            ("", {**VALID_NOTICE, "kind": "tool_call_as_text"}), ("First.", None)
        ]
        make_agent(stream=stream).run_conversation("first", conversation_history=[], task_id="writer")
        event = next(m for m in db.get_messages_as_conversation(sid)
                     if is_metadata_only_tool_notice(m))
        calls = [{"id": f"call_{i}", "type": "function",
                  "function": {"name": "read_file", "arguments": "{}"}} for i in range(2)]
        user = {"role": "user", "content": "old question"}
        assistant = {"role": "assistant", "content": "", "tool_calls": calls}
        results = [{"role": "tool", "tool_call_id": call["id"], "content": "result"}
                   for call in calls]
        history = [user, event, {"role": "user", "content": "dropped"},
                   {"role": "assistant", "content": "dropped"},
                   assistant, *results, {"role": "assistant", "content": "answered"}]
        agent = make_agent(stream=stream)
        # Simulate a plugin that rewrites the kept assistant's arguments but
        # preserves the two results. The assistant is not content-matchable;
        # its first result becomes the nearest mapped successor.
        def rewritten_engine(input_rows, **kwargs):
            modified = {**assistant, "tool_calls": [
                {**call, "function": {**call["function"], "arguments": '{"changed":true}'}}
                for call in calls]}
            return [user, {"role": "user", "content": "summary"}, modified,
                    *results, {"role": "assistant", "content": "answered"}]
        agent.context_compressor.compress = rewritten_engine
        compressed, _ = agent._compress_context(history, "system", approx_tokens=120_000)
        event_at = next(i for i, row in enumerate(compressed)
                        if is_metadata_only_tool_notice(row))
        assert compressed[event_at + 1].get("tool_calls"), "notice split a parallel tool run"
        assert [row["tool_call_id"] for row in compressed if row.get("role") == "tool"] == [
            call["id"] for call in calls]

    @pytest.mark.parametrize("survives", ["predecessor", "neither"])
    @pytest.mark.parametrize("retains_stamp", [False, True])
    def test_compaction_notice_without_successor_uses_original_boundary(
        self, notice_env, stream, survives, retains_stamp
    ):
        make_agent, handler, db, sid, _ = notice_env
        handler.response_queue[:] = [
            ("", {**VALID_NOTICE, "kind": "tool_call_as_text"}), ("First.", None)
        ]
        make_agent(stream=stream).run_conversation("first", conversation_history=[], task_id="writer")
        event = next(m for m in db.get_messages_as_conversation(sid)
                     if is_metadata_only_tool_notice(m))
        user = {"role": "user", "content": "preserved head"}
        # The folded middle carries real weight: upstream's commit path re-anchors the
        # just-delivered reply (#118900) AND the last user turn behind the engine output, so a
        # candidate built from one-word rows would not shrink and the commit-site anti-growth
        # guard would refuse the whole compaction (fixture artefact, not the contract under test).
        history = [user, event, {"role": "assistant", "content": "dropped " * 200},
                   {"role": "user", "content": "dropped too"},
                   {"role": "assistant", "content": "also dropped"}]
        agent = make_agent(stream=stream)
        def engine(input_rows, **kwargs):
            predecessor = input_rows[0] if retains_stamp else user
            return ([predecessor] if survives == "predecessor" else []) + [
                {"role": "assistant", "content": "summary"}]
        agent.context_compressor.compress = engine
        compressed, _ = agent._compress_context(history, "system", approx_tokens=120_000)
        assert compressed is not history
        event_at = next(i for i, row in enumerate(compressed)
                        if is_metadata_only_tool_notice(row))
        # The notice follows its surviving predecessor, or the engine's output (the summary
        # boundary) when nothing survived. Rows the commit path re-anchors around the engine
        # output (#118900 reply, the user-turn anchor) must never pull it off that neighbour.
        assert event_at >= 1
        assert compressed[event_at - 1]["content"] == (
            "preserved head" if survives == "predecessor" else "summary")

    def test_compaction_notice_short_overlap_cannot_rebind_to_equal_tail(self, notice_env, stream):
        make_agent, handler, db, sid, _ = notice_env
        handler.response_queue[:] = [
            ("", {**VALID_NOTICE, "kind": "tool_call_as_text"}), ("First.", None)
        ]
        make_agent(stream=stream).run_conversation("first", conversation_history=[], task_id="writer")
        event = next(m for m in db.get_messages_as_conversation(sid)
                     if is_metadata_only_tool_notice(m))
        twin = {"role": "user", "content": "same"}
        history = [twin, event, dict(twin), {"role": "assistant", "content": "dropped"}]
        agent = make_agent(stream=stream)
        agent.context_compressor.compress = lambda input_rows, **kwargs: [dict(twin)]
        compressed, _ = agent._compress_context(history, "system", approx_tokens=120_000)
        # Exactly one twin survives and the notice sits right behind it (never rebound to the
        # equal tail twin). Upstream #118900 re-anchors the folded assistant reply after the
        # engine output, so the list is longer than the engine's two rows.
        assert [m.get("content") for m in compressed if m.get("role") == "user"] == ["same"]
        assert compressed[0]["content"] == "same"
        assert is_metadata_only_tool_notice(compressed[1])

    def test_plugin_equal_head_cannot_match_overlapping_tail(self, notice_env, stream):
        make_agent, handler, db, sid, _ = notice_env
        handler.response_queue[:] = [
            ("", {**VALID_NOTICE, "kind": "tool_call_as_text"}), ("First.", None)
        ]
        make_agent(stream=stream).run_conversation("first", conversation_history=[], task_id="writer")
        event = next(m for m in db.get_messages_as_conversation(sid)
                     if is_metadata_only_tool_notice(m))
        twin = {"role": "user", "content": "same"}
        history = [twin, event, {"role": "assistant", "content": "dropped"}, dict(twin)]
        agent = make_agent(stream=stream)
        agent.context_compressor.compress = lambda rows, **kw: [dict(twin)]
        compressed, _ = agent._compress_context(history, "system", approx_tokens=120_000)
        # See test_compaction_notice_short_overlap_cannot_rebind_to_equal_tail (#118900).
        assert [m.get("content") for m in compressed if m.get("role") == "user"] == ["same"]
        assert compressed[0]["content"] == twin["content"]
        assert is_metadata_only_tool_notice(compressed[1])

    def test_lcm_stamp_anchors_notice_before_rewritten_kept_successor(
        self, notice_env, stream, tmp_path
    ):
        from plugins.context_engine.lcm.config import LCMConfig
        from plugins.context_engine.lcm.engine import LCMEngine

        make_agent, handler, db, sid, _ = notice_env
        handler.response_queue[:] = [
            ("", {**VALID_NOTICE, "kind": "tool_call_as_text"}), ("First.", None)
        ]
        make_agent(stream=stream).run_conversation("first", conversation_history=[], task_id="writer")
        event = next(m for m in db.get_messages_as_conversation(sid)
                     if is_metadata_only_tool_notice(m))
        history = [{"role": "user", "content": "head"}, event,
                   {"role": "user", "content": "original successor"},
                   {"role": "assistant", "content": "discarded " * 200},
                   {"role": "user", "content": "tail"}]
        agent = make_agent(stream=stream)
        agent.session_id = "lcm-stamp-rewrite"
        cc = LCMEngine(config=LCMConfig(database_path=str(tmp_path / "lcm.db")),
                       hermes_home=str(tmp_path))
        cc.on_session_start(agent.session_id, hermes_home=str(tmp_path))
        def rewritten(rows, **kw):
            return [dict(rows[0]), {"role": "assistant", "content": "summary"},
                    {**rows[1], "content": "rewritten successor", "_src_idx": 1},
                    {**rows[3], "_src_idx": 3}]
        agent.context_compressor = cc
        try:
            with patch.object(cc, "compress", side_effect=rewritten):
                compressed, _ = agent._compress_context(history, "system", approx_tokens=120_000)
            assert [m.get("content") for m in compressed] == [
                "head", "summary", "", "rewritten successor", "tail"
            ]
            assert is_metadata_only_tool_notice(compressed[2])
            assert all("_src_idx" not in row for row in compressed)
        finally:
            cc.shutdown()

    def test_stamped_predecessor_cannot_be_overridden_by_equal_tail(
        self, notice_env, stream, tmp_path
    ):
        from plugins.context_engine.lcm.config import LCMConfig
        from plugins.context_engine.lcm.engine import LCMEngine

        make_agent, handler, db, sid, _ = notice_env
        handler.response_queue[:] = [
            ("", {**VALID_NOTICE, "kind": "tool_call_as_text"}), ("First.", None)
        ]
        make_agent(stream=stream).run_conversation("first", conversation_history=[], task_id="writer")
        event = next(m for m in db.get_messages_as_conversation(sid)
                     if is_metadata_only_tool_notice(m))
        twin = {"role": "user", "content": "same"}
        history = [twin, event, {"role": "assistant", "content": "dropped " * 200},
                   dict(twin)]
        agent = make_agent(stream=stream)
        agent.session_id = "lcm-stamped-predecessor"
        cc = LCMEngine(config=LCMConfig(database_path=str(tmp_path / "lcm.db")),
                       hermes_home=str(tmp_path))
        cc.on_session_start(agent.session_id, hermes_home=str(tmp_path))
        agent.context_compressor = cc
        try:
            with patch.object(cc, "compress", side_effect=lambda rows, **kw: [
                {"role": "assistant", "content": "summary"}, {**rows[0], "_src_idx": 0}
            ]):
                compressed, _ = agent._compress_context(history, "system", approx_tokens=120_000)
            assert [m.get("content") for m in compressed] == ["summary", "same", ""]
            assert is_metadata_only_tool_notice(compressed[-1])
        finally:
            cc.shutdown()

    def test_same_request_id_retry_has_one_durable_event(self, notice_env, stream):
        make_agent, handler, db, sid, statuses = notice_env
        notice = {**VALID_NOTICE, "kind": "tool_call_as_text", "request_id": "same-rid"}
        handler.response_queue.extend([("", notice), ("", notice), ("Done.", None)])
        result = make_agent(stream=stream).run_conversation("hello", conversation_history=[], task_id="t1")
        assert result["final_response"] == "Done."
        assert len(_chat_requests(handler)) == 3
        assert sum("Tool call not executed" in text for text in _lifecycle_texts(statuses)) == 1
        assert len([r for r in db.get_messages(sid) if r["display_kind"] == CONFAB_NOTICE_DISPLAY_KIND]) == 1

    def test_scaffold_notice_preserves_in_band_tool_guard(self, notice_env, stream):
        make_agent, handler, db, sid, statuses = notice_env
        guard = "Tool call not executed. Re-issue using the native interface."
        handler.response_queue.append((guard, dict(VALID_NOTICE)))
        result = make_agent(stream=stream).run_conversation("hello", conversation_history=[], task_id="t1")
        assert len(_chat_requests(handler)) == 1
        assert result["final_response"] == guard
        assert len(_confab_statuses(statuses)) == 1
        assert [r["content"] for r in db.get_messages(sid) if r["role"] == "assistant"] == [guard]

    @pytest.mark.parametrize("kind", ["tool_call_unparseable", "tool_call_as_text"])
    @pytest.mark.parametrize("prose", ["", "Work is incomplete."])
    def test_tool_notice_recovers_before_empty_response(self, notice_env, stream, kind, prose):
        make_agent, handler, db, sid, statuses = notice_env
        notice = {**VALID_NOTICE, "kind": kind, "grammar": "opaque-label"}
        handler.response_queue.extend([(prose, notice), ("Recovered model answer.", None)])
        agent = make_agent(stream=stream)
        result = agent.run_conversation("hello", conversation_history=[], task_id="t1")
        assert len(_chat_requests(handler)) == 2
        assert not getattr(agent, "_empty_content_retries", 0)
        correction = _chat_requests(handler)[1]["messages"][-1]["content"]
        assert "re-issue" in correction.lower()
        assert ("JSON" in correction) == (kind == "tool_call_unparseable")
        assert ("native" in correction.lower()) == (kind == "tool_call_as_text")
        assert result["final_response"] == "Recovered model answer."
        assert all(correction not in (r["content"] or "") for r in db.get_messages(sid))
        notices = [r for r in db.get_messages(sid) if r["display_kind"] == CONFAB_NOTICE_DISPLAY_KIND]
        assert len(notices) == 1
        metadata = notices[0]["display_metadata"]
        if isinstance(metadata, str):
            metadata = json.loads(metadata)
        assert metadata[CONFAB_NOTICE_KEY] == notice
        assert not _confab_statuses(statuses)
        assert [r["content"] for r in db.get_messages(sid) if r["role"] == "assistant"] == ["Recovered model answer."]

        history = db.get_messages_as_conversation(sid)
        handler.captured_requests = []
        handler.response_queue.append(("second", None))
        make_agent(stream=stream).run_conversation("again", conversation_history=history, task_id="t2")
        requests = _chat_requests(handler)
        assert len(requests) == 1
        blob = json.dumps(requests[0]["messages"])
        assert "display_kind" not in blob
        assert "display_metadata" not in blob
        assert notice["grammar"] not in blob
        assert correction not in blob
        assert "Recovered model answer." in blob

    @pytest.mark.parametrize("kind", ["tool_call_unparseable", "tool_call_as_text"])
    def test_tool_notice_recovery_exhausts_shared_budget(self, notice_env, stream, kind):
        make_agent, handler, db, sid, statuses = notice_env
        handler.response_queue.extend([
            ("", {**VALID_NOTICE, "kind": kind, "request_id": f"attempt-{i}"})
            for i in range(6)
        ])
        agent = make_agent(stream=stream)
        result = agent.run_conversation("hello", conversation_history=[], task_id="t1")
        assert len(_chat_requests(handler)) == 4
        assert result["failed"] is True
        assert not getattr(agent, "_empty_content_retries", 0)
        assert not any(m.get("_dropped_toolcall_nudge") for m in result["messages"])
        assert len([r for r in db.get_messages(sid) if r["display_kind"] == CONFAB_NOTICE_DISPLAY_KIND]) == 4
        # No MODEL-authored assistant row survives (the re-prompt pairs are scaffolding). The
        # Hermes-authored ``failed_turn`` boundary upstream appends to close a failed turn's
        # user tail (8f0322da5b8; the fork gateway's _hmwa_close_failed_turn, #108033) is allowed.
        assert not [r for r in db.get_messages(sid)
                    if r["role"] == "assistant" and r.get("display_kind") != "failed_turn"]

    def test_tool_notice_and_dropped_call_share_budget(self, notice_env, stream):
        make_agent, handler, db, sid, statuses = notice_env
        handler.response_queue.extend([
            ("Trying.", None, "tool_calls"),
            ("", {**VALID_NOTICE, "kind": "tool_call_unparseable"}),
            ("Trying again.", None, "tool_calls"),
            ("", {**VALID_NOTICE, "kind": "tool_call_as_text", "request_id": "last"}),
        ])
        agent = make_agent(stream=stream)
        result = agent.run_conversation("hello", conversation_history=[], task_id="t1")
        assert len(_chat_requests(handler)) == 4
        assert result["failed"] is True
        assert not getattr(agent, "_empty_content_retries", 0)
        assert not any(m.get("_dropped_toolcall_nudge") for m in result["messages"])
        # No MODEL-authored assistant row survives (the re-prompt pairs are scaffolding). The
        # Hermes-authored ``failed_turn`` boundary upstream appends to close a failed turn's
        # user tail (8f0322da5b8; the fork gateway's _hmwa_close_failed_turn, #108033) is allowed.
        assert not [r for r in db.get_messages(sid)
                    if r["role"] == "assistant" and r.get("display_kind") != "failed_turn"]

    def test_status_shown_once_and_row_persisted(self, notice_env, stream):
        make_agent, handler, db, sid, statuses = notice_env
        handler.response_queue.append(("All good here.", dict(VALID_NOTICE)))

        agent = make_agent(stream=stream)
        agent.run_conversation("hello", conversation_history=[], task_id="t1")

        # 1. Current-turn warning, delivered out of band, exactly once.
        assert len(_confab_statuses(statuses)) == 1

        # 2. Durable triage record on the assistant row.
        rows = [r for r in db.get_messages(sid) if r["role"] == "assistant"]
        assert rows, "no assistant row persisted"
        row = rows[-1]
        assert row["display_kind"] == CONFAB_NOTICE_DISPLAY_KIND
        meta = row["display_metadata"]
        if isinstance(meta, str):
            meta = json.loads(meta)
        assert meta[CONFAB_NOTICE_KEY] == VALID_NOTICE
        assert meta[CONFAB_NOTICE_KEY]["version"] == 1
        assert meta[CONFAB_NOTICE_KEY]["kind"] == "scaffold_confab_removed"

        # 3. Assistant content is byte-identical to the cleaned model text —
        #    nothing appended, nothing prepended.
        assert row["content"] == "All good here."

    def test_next_request_carries_neither_field_nor_notice_text(
        self, notice_env, stream
    ):
        """Asserted on the OUTGOING wire bytes, not on internal state."""
        make_agent, handler, db, sid, statuses = notice_env
        handler.response_queue.append(("All good here.", dict(VALID_NOTICE)))
        handler.response_queue.append(("second", None))

        agent1 = make_agent(stream=stream)
        agent1.run_conversation("hello", conversation_history=[], task_id="t1")

        # Turn N+1 — fresh agent, history reloaded from the store.
        history = db.get_messages_as_conversation(sid)
        assert any(m.get("display_kind") == CONFAB_NOTICE_DISPLAY_KIND for m in history)

        handler.captured_requests = []
        agent2 = make_agent(stream=stream)
        agent2.run_conversation("again", conversation_history=history, task_id="t2")

        reqs = _chat_requests(handler)
        assert reqs, "turn N+1 made no provider request"
        for req in reqs:
            blob = json.dumps(req.get("messages", []))
            assert "display_kind" not in blob
            assert "display_metadata" not in blob
            assert CONFAB_NOTICE_FIELD not in blob
            assert "scaffold_confab_removed" not in blob
            assert VALID_NOTICE["request_id"] not in blob
            assert "onfabulation" not in blob
            for m in req.get("messages", []):
                assert "display_kind" not in m
                assert "display_metadata" not in m

    def test_todays_bridge_behavior_unchanged(self, notice_env, stream):
        """No extension field (in-band marker era) → nothing changes."""
        make_agent, handler, db, sid, statuses = notice_env
        handler.response_queue.append(("All good here.", None))

        agent = make_agent(stream=stream)
        agent.run_conversation("hello", conversation_history=[], task_id="t1")

        assert _confab_statuses(statuses) == []
        rows = [r for r in db.get_messages(sid) if r["role"] == "assistant"]
        assert rows[-1]["display_kind"] is None
        assert rows[-1]["display_metadata"] in (None, "", {})
        assert rows[-1]["content"] == "All good here."

    def test_invalid_notice_is_ignored_not_displayed_or_persisted(
        self, notice_env, stream
    ):
        """Spec test 7 — unvalidated data never becomes trusted status."""
        make_agent, handler, db, sid, statuses = notice_env
        handler.response_queue.append(
            ("All good here.", {**VALID_NOTICE, "version": 99})
        )

        agent = make_agent(stream=stream)
        agent.run_conversation("hello", conversation_history=[], task_id="t1")

        assert _confab_statuses(statuses) == []
        rows = [r for r in db.get_messages(sid) if r["role"] == "assistant"]
        assert rows[-1]["display_kind"] is None
