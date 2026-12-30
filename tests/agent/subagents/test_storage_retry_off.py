"""``delegation.storage_retry`` off (the default): a child whose turn dies on a busy session database ends exactly as it
did before the retry existed, apart from the error text, which now names the refused write and its holder.

``storage_retry_off_trace.json`` is that failed turn as main recorded it (ca2edbd256e, before this switch): what the
model was sent, the turn's result, the stored rows, the completion entry and the durable record (its ``unit_store``: null
came later, with t_4bb8bba2). This file imports
nothing the switch added, so the recording can be repeated on any commit: ``RECORD_STORAGE_TRACE=<path>``.
"""

import copy
import json
import os
import re
import sqlite3
from pathlib import Path
from unittest.mock import patch

import pytest

from persistence.conversation.messages import ConversationRequest
from persistence_assembly import store_location
from run_agent import AIAgent
from tests.agent.test_tool_call_incremental_persistence import (
    _attach_real_session_db, _make_agent, _make_tool_defs, _mock_response, _mock_tool_call,
)
from tests.fixtures.storage_holder import raw_holder
from tests.fixtures.storage_read import conversation
from tests.tools.test_delegate_continue import _completion, _parent
from tests.tools.test_delegate_resumable import _db_rows
from tools.registry import ToolEntry, registry

TRACE = Path(__file__).with_name("storage_retry_off_trace.json")
SCHEMA = {"type": "object", "properties": {"answer": {"type": "string"}}, "required": ["answer"]}


class _BusyChild:
    """One delegated real child on the real store. The write lock is taken by another connection as *blocked* starts
    and released when the turn has ended, so every write of the turn's end is refused too."""

    def __init__(self, monkeypatch, *, blocked, schema=None):
        self.requests, self.results, self.ran, self.schema = [], [], [], schema
        self.parent = _parent()
        self.path = store_location(self.parent.persistence.scope)
        self.lock = sqlite3.connect(self.path, isolation_level=None, check_same_thread=False)
        self.blocked, self.held = blocked, False
        entry = ToolEntry(
            name="web_search", toolset="web", schema=_make_tool_defs("web_search")[0]["function"],
            handler=lambda args: self.ran.append(1) or '{"result":"ok"}', check_fn=None, requires_env=[],
            is_async=False, description="", emoji="")
        original = registry.get_entry
        monkeypatch.setattr(registry, "get_entry",
                            lambda name, **kw: entry if name == entry.name else original(name, **kw))
        self.child = _make_agent(self.path.parent)
        self.db = _attach_real_session_db(self.child, self.path, "busy-child")
        self._block(monkeypatch)
        self._delegate()

    def _take(self):
        if not self.held:
            self.held = True
            holder = raw_holder(self.db)
            holder._TRANSCRIPT_WRITE_PATIENCE_S = holder._WRITE_PATIENCE_S = 0.3
            self.lock.execute("BEGIN IMMEDIATE")

    def _block(self, monkeypatch):
        child, messages = self.child, type(self.db.messages)
        record, flush, run = messages.record_tool_attempt, child._flush_messages_to_session_db, child.run_conversation

        def record_tool_attempt(store, *args, **kwargs):
            if self.blocked == "tool start":
                self._take()
            return record(store, *args, **kwargs)

        def flush_messages(rows, *args, **kwargs):
            if self.blocked == "tool result" and rows[-1].get("role") == "tool":
                self._take()
            return flush(rows, *args, **kwargs)

        def run_conversation(*args, **kwargs):
            result = run(*args, **kwargs)
            self.results.append(copy.deepcopy(result))
            if self.lock.in_transaction:
                self.lock.execute("ROLLBACK")
            return result

        def model(**kwargs):
            self.requests.append(copy.deepcopy(kwargs["messages"]))
            if len(self.requests) == 1:
                return _mock_response(content="", finish_reason="tool_calls",
                                      tool_calls=[_mock_tool_call(call_id="call_1")])
            return _mock_response(content='{"answer": "done"}')

        monkeypatch.setattr(messages, "record_tool_attempt", record_tool_attempt)
        monkeypatch.setattr(child, "_flush_messages_to_session_db", flush_messages)
        monkeypatch.setattr(child, "run_conversation", run_conversation)
        child.client.chat.completions.create.side_effect = model

    def _delegate(self):
        from agent.subagents.spawn import delegate_task
        task = {"goal": "look it up", **({"output_schema": self.schema} if self.schema else {})}
        try:
            # A class, not a mock: the turn also calls static methods through ``run_agent.AIAgent``.
            build = type("BusyAgent", (AIAgent,), {"__new__": lambda cls, **_kw: self.child})
            with patch("run_agent.AIAgent", build):
                out = json.loads(delegate_task(tasks=[task], background=True, parent_agent=self.parent))
                self.entry, = _completion(out["delegation_id"])["results"]
            self.record = _db_rows(self.parent)[out["subagent_ids"][0]]
            self.stored = conversation(self.parent.persistence, "busy-child", ConversationRequest(repair_alternation=False))
        finally:
            self.lock.close()

    def trace(self):
        return {"requests": self.requests, "results": self.results, "tool_runs": len(self.ran), "stored": self.stored,
                "entry": self.entry, "record": self.record}


# What differs between two runs of one commit: clocks, durations, ids, paths, the checkout.
_VOLATILE_KEYS = re.compile(r"(_at|_ts|_seconds|_age|_pid|_mtime)$|^(timestamp|cwd|start_cwd|worktrees_at_start|"
                            r"repo_baselines|pin_paths|turn_id|message_uid|_message_uid|unit_id|delegation_id|subagent_id|"
                            r"endpoint|tool_call_uids|_tool_call_uids|placement)$")
_IDS = re.compile(r"\b(?:deleg|sa|msg|turn|tc)[-_][0-9a-zA-Z_-]*[0-9a-f]{6,}|\b[0-9a-f]{12,}\b|\b\d+(?:\.\d+)?s\b|/[\w./-]*tmp[\w./-]*")
# The error text: this PR adds the refused write and its holder at the end of the stop message.
_REFUSED = re.compile(r" ?\[state\.db write-lock holder: [^\]]*\]")


def _normal(value):
    if isinstance(value, dict):
        return {str(k): "<volatile>" if v is not None and _VOLATILE_KEYS.search(str(k)) else _normal(v)
                for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_normal(v) for v in value]
    if isinstance(value, str):
        return _IDS.sub("<id>", _REFUSED.sub("", value))
    return value if value is None or isinstance(value, (bool, int, float)) else f"<{type(value).__name__}>"


def _dump(trace):
    return json.dumps(_normal(trace), indent=1, sort_keys=True, ensure_ascii=False) + "\n"


def test_with_the_switch_off_a_failed_turn_leaves_mains_trace(monkeypatch):
    turn = _BusyChild(monkeypatch, blocked="tool start")
    assert [m["role"] for m in turn.requests[0]] == ["system", "user"]
    got = _dump(turn.trace())
    if path := os.environ.get("RECORD_STORAGE_TRACE"):
        Path(path).write_text(got, encoding="utf-8")
        pytest.skip("recorded")
    assert got == TRACE.read_text(encoding="utf-8")
    assert "refused write: record_tool_attempt" in turn.results[0]["error"]  # the one difference


def test_a_schema_correction_never_runs_on_rows_the_store_refused(monkeypatch):
    """Reachable with the switch off. The lock is free again when the correction would start: it took the unsaved tool
    result as history, marked it saved and answered on top of it, so the stored transcript had a hole."""
    turn = _BusyChild(monkeypatch, blocked="tool result", schema=SCHEMA)

    assert turn.ran == [1] and turn.results[0]["failure_reason"] == "session_persistence_failed:locked"
    assert len(turn.requests) == 1 and len(turn.results) == 1
    assert turn.entry["status"] == "failed" and turn.entry["schema_valid"] is False
    unsaved = [m for m in turn.results[0]["messages"] if m["role"] == "tool"]
    assert unsaved and not any(m.get("_db_persisted") for m in unsaved)
    assert [m["role"] for m in turn.stored] == ["user", "assistant"]  # nothing was answered on top of the hole
