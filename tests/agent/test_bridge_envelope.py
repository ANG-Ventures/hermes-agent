"""The conversation envelope a bridge lane is handed with each chat request (``agent/fork_ext/bridge_envelope.py``).

Real ``AIAgent``s on a profile with ``owns_transcript`` build real requests against a fake client. ``_accepts`` holds an
envelope to the rules of ``parseEnvelope`` in claude-bpx: exactly one row per message that is not system or developer,
at that message's index, with a well-formed uid, kind, call id and branch.
"""

from __future__ import annotations

import copy
import json
import re
from dataclasses import dataclass, field
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

import providers
from agent.background_review import build_cache_parity_fork
from agent.fork_ext import bridge_envelope, relay_headers
from agent.fork_ext.bridge_envelope import ENVELOPE_KEY, row_kind, skipped_envelopes
from agent.message_metadata import REQUEST_IDENTITY, reply_call_id, stamp_reply_call_id
from agent.plugin_session_fork import PLUGIN_FORK_TASK
from agent.side_question import answer_side_question
from agent.turn_request_assembly import assemble_api_request
from providers.base import ProviderProfile
from run_agent import AIAgent
from tests.gateway.fixtures.storage_handles import close_storage_handles, storage_handle

BRIDGE, PLAIN = "test-bridge", "test-plain"
CALL_ID = "apollo:0123456789abcdef"
KINDS = {"human", "model", "tool_result", "compaction_summary", "harness_notice", "interrupt_close"}


def uid(n: int) -> str:
    return f"{n:032x}"


@dataclass
class _Recording(ProviderProfile):
    """Records the context values each request offers the profile."""

    seen: list = field(default_factory=list)

    def build_api_kwargs_extras(self, *, reasoning_config=None, **context):
        self.seen.append(context)
        return {}, {}


@pytest.fixture
def lanes(monkeypatch):
    profiles = {
        BRIDGE: _Recording(name=BRIDGE, base_url="http://127.0.0.1:9/v1", owns_transcript=True),
        PLAIN: _Recording(name=PLAIN, base_url="http://127.0.0.1:9/v1"),
    }
    real = providers.get_provider_profile
    monkeypatch.setattr(providers, "get_provider_profile", lambda name: profiles.get(name) or real(name))
    monkeypatch.setattr(relay_headers, "_call_id_profile", lambda: "apollo")
    return profiles


class _Provider:
    """The one fake client every agent of a test talks to; keeps each request and answers in order."""

    def __init__(self):
        self.requests: list[dict] = []
        self.replies: list = []
        self.client = MagicMock()
        self.client.chat.completions.create.side_effect = self._create

    def _create(self, **kwargs):
        self.requests.append(copy.deepcopy(kwargs))
        return self.replies.pop(0)


def _reply(content="", *calls):
    tool_calls = [SimpleNamespace(id=i, type="function", function=SimpleNamespace(name=n, arguments="{}")) for i, n in calls]
    message = SimpleNamespace(content=content, tool_calls=tool_calls or None)
    return SimpleNamespace(choices=[SimpleNamespace(message=message, finish_reason="tool_calls" if calls else "stop")],
                           model="m", usage=None)


@pytest.fixture
def provider(lanes, monkeypatch):
    fake = _Provider()
    monkeypatch.setattr("agent.title_generator.maybe_auto_title", lambda *a, **k: None)
    tools = [{"type": "function", "function": {"name": "web_search", "description": "s",
                                               "parameters": {"type": "object", "properties": {}}}}]
    with (patch("tools.schemas.get_tool_definitions", return_value=tools),
          patch("tools.schemas.check_toolset_requirements", return_value={}),
          patch("agent.process_bootstrap.OpenAI", return_value=fake.client),
          patch("agent.model_metadata.fetch_model_metadata", return_value={}),
          patch("tools.calls.handle_function_call", return_value=json.dumps({"result": "42"}))):
        yield fake


def _agent(provider_name=BRIDGE, **kwargs) -> AIAgent:
    agent = AIAgent(api_key="k", base_url="http://127.0.0.1:9/v1", provider=provider_name, api_mode="chat_completions",
                    model="m", quiet_mode=True, skip_context_files=True, skip_memory=True, skip_background_review=True,
                    **kwargs)
    agent._cached_system_prompt = "Follow the task."
    agent.compression_enabled = agent.save_trajectories = False
    agent._current_turn_timestamp = 0.0
    return agent


def _request(agent, messages) -> dict:
    """One request through the ordinary builder; the kwargs the client would get."""
    built = assemble_api_request(
        agent, messages=messages, current_turn_user_idx=len(messages) - 1, _ext_prefetch_cache=None,
        _plugin_user_context=None, active_system_prompt="Follow the task.", pending_moa_prepared_request=None,
        request_logger=MagicMock())
    return agent._build_api_kwargs(built.api_messages)


def _envelope(lanes, agent, messages) -> dict:
    """The checked envelope of one request a bridge agent builds."""
    kwargs = _request(agent, messages)
    return _accepts(lanes[BRIDGE].seen[-1][ENVELOPE_KEY], kwargs["messages"])


def _accepts(envelope: dict, messages: list) -> dict:
    assert envelope["v"] == 1 and re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", envelope["conversation_id"])
    assert envelope["segment_id"] is None or envelope["segment_id"]
    branch = envelope["branch"]
    assert branch["kind"] in {"main", "review", "fork", "side_question", "aux"}
    assert (branch["branch_id"] is None if branch["kind"] == "main"
            else re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", branch["branch_id"]))
    needed = [i for i, m in enumerate(messages) if m["role"] not in ("system", "developer")]
    assert [row["i"] for row in envelope["messages"]] == needed
    for row in envelope["messages"]:
        assert row["kind"] in KINDS
        assert all(re.fullmatch(r"[0-9a-f]{32}", u) for u in [row["uid"], *row["absorbed"]])
        assert len({row["uid"], *row["absorbed"]}) == 1 + len(row["absorbed"])
        assert row["call_id"] is None or row["kind"] == "model"
        assert all(u for u in row["tool_call_uids"].values())
    json.dumps(envelope)
    return envelope


def _envelopes(lanes, provider) -> list[dict]:
    """The envelope of every request sent so far, each checked against the body it went out with."""
    offered = [context[ENVELOPE_KEY] for context in lanes[BRIDGE].seen]
    assert len(offered) == len(provider.requests)
    return [_accepts(e, r["messages"]) for e, r in zip(offered, provider.requests)]


def _skips_since(before: dict) -> dict:
    return {k: n - before.get(k, 0) for k, n in skipped_envelopes().items() if n != before.get(k, 0)}


def _user(n, text, **fields):
    return {"role": "user", "content": text, "message_uid": uid(n), **fields}


# ── rows ─────────────────────────────────────────────────────────────────────────────────────


def test_a_system_prompt_needs_no_row_and_a_prefill_costs_the_envelope(lanes, provider):
    agent = _agent()
    kwargs = _request(agent, [_user(1, "hello")])
    envelope = _accepts(lanes[BRIDGE].seen[-1][ENVELOPE_KEY], kwargs["messages"])
    assert [(r["i"], r["uid"], r["kind"]) for r in envelope["messages"]] == [(1, uid(1), "human")]
    assert envelope["conversation_id"] == envelope["segment_id"] == agent.session_id
    assert envelope["branch"] == {"kind": "main", "branch_id": None, "parent_conversation_id": None,
                                  "parent_message_uid": None}
    assert ENVELOPE_KEY not in json.dumps(kwargs, default=str) and REQUEST_IDENTITY not in json.dumps(kwargs, default=str)

    before = skipped_envelopes()
    agent.prefill_messages = [{"role": "user", "content": "example"}, {"role": "assistant", "content": "sample"}]
    _request(agent, [_user(1, "hello")])
    assert ENVELOPE_KEY not in lanes[BRIDGE].seen[-1]
    assert _skips_since(before) == {"no_uid": 1}


def test_a_proxy_names_the_models_whose_lane_owns_the_transcript(lanes, provider):
    """One provider, several upstreams: only a request for the bridge's model is handled as a bridge request."""
    lanes[PLAIN].owns_transcript_for = lambda model: model == "on-a-bridge"
    closed = {"role": "assistant", "content": "Operation interrupted.", "finish_reason": "interrupt_close",
              "message_uid": uid(2)}
    for model, owned in (("on-a-bridge", True), ("elsewhere", False)):
        agent = _agent(PLAIN)
        agent.model = model
        kwargs = _request(agent, [_user(1, "one"), closed, _user(3, "two")])
        context = lanes[PLAIN].seen[-1]
        assert (ENVELOPE_KEY in context) is owned
        if owned:
            _accepts(context[ENVELOPE_KEY], kwargs["messages"])
        assert ("assistant" in [m["role"] for m in kwargs["messages"]]) is not owned  # the interrupt-close row
        assert (relay_headers.stamp_call_id(agent, kwargs) is not None) is owned


def _compacted_history() -> list[dict]:
    calls = [{"id": "call_x", "type": "function", "function": {"name": "web_search", "arguments": a}}
             for a in ('{"q": 1}', '{"q": 2}')]
    ours = {"role": "assistant", "content": "", "message_uid": uid(4), "tool_calls": calls,
            "_tool_call_uids": {"call_x": [uid(14), uid(15)]}}
    stamp_reply_call_id(ours, CALL_ID)
    return [
        {"role": "assistant", "content": "[CONTEXT COMPACTION] earlier work", "message_uid": uid(1),
         "_compressed_summary": True},
        _user(2, "first", _absorbed_message_uids=[uid(3)]),
        ours,
        {"role": "tool", "content": "r1", "tool_call_id": "call_x", "message_uid": uid(5), "_tool_call_uid": uid(14)},
        {"role": "tool", "content": "r2", "tool_call_id": "call_x", "message_uid": uid(6), "_tool_call_uid": uid(15)},
        {"role": "assistant", "content": "from another provider", "message_uid": uid(7)},
        _user(8, "now this"),
    ]


def test_a_compacted_history_names_every_row(lanes, provider):
    history = _compacted_history()
    body = _request(_agent(), history)["messages"]
    rows = _accepts(lanes[BRIDGE].seen[-1][ENVELOPE_KEY], body)["messages"]
    assert [r["kind"] for r in rows] == ["compaction_summary", "human", "model", "tool_result", "tool_result", "model",
                                         "human"]
    assert rows[1]["absorbed"] == [uid(3)]
    assert [r["call_id"] for r in rows if r["kind"] == "model"] == [CALL_ID, None]
    # The repeated id is renamed on the wire; the map follows the ids of the body, the stored one stays as it was.
    sent = [call["id"] for call in body[rows[2]["i"]]["tool_calls"]]
    assert len(set(sent)) == 2 and sent == [body[r["i"]]["tool_call_id"] for r in rows[3:5]]
    assert rows[2]["tool_call_uids"] == dict(zip(sent, [uid(14), uid(15)]))
    assert [r["tool_call_uid"] for r in rows[3:5]] == [uid(14), uid(15)]
    assert history == _compacted_history()


def test_rows_folded_on_the_request_copy_keep_every_uid_or_lose_the_envelope(lanes, provider):
    """A thinking-only turn is dropped on the request copy, which folds the user rows around it."""
    thinking = {"role": "assistant", "content": "", "reasoning_content": "hm", "reasoning": "hm", "message_uid": uid(2)}
    kwargs = _request(_agent(), [_user(1, "one"), thinking, _user(3, "two", _absorbed_message_uids=[uid(4)])])
    assert [m["role"] for m in kwargs["messages"]] == ["system", "user"]
    [row] = _accepts(lanes[BRIDGE].seen[-1][ENVELOPE_KEY], kwargs["messages"])["messages"]
    assert (row["uid"], row["absorbed"], row["kind"]) == (uid(1), [uid(3), uid(4)], "human")

    before = skipped_envelopes()
    _request(_agent(), [_user(1, "one"), thinking, {"role": "user", "content": "nobody named this"}])
    assert ENVELOPE_KEY not in lanes[BRIDGE].seen[-1]
    assert _skips_since(before) == {"no_uid": 1}


@pytest.mark.parametrize("fields, kind", [
    ({}, "human"),
    ({"content": "[System: looks like a notice]"}, "human"),  # never decided from the text
    ({"display_kind": "steer"}, "human"),
    ({"display_kind": "model_switch"}, "harness_notice"),
    ({"display_kind": "a kind of a later release"}, "harness_notice"),
    ({"origin": "wake"}, "harness_notice"),
    ({"origin": "human", "display_kind": "hidden"}, "human"),
    ({"_todo_snapshot_synthetic": True}, "harness_notice"),
    ({"_compressed_summary": True, "display_kind": "hidden"}, "compaction_summary"),
    ({"role": "assistant"}, "model"),
    ({"role": "assistant", "display_kind": "failed_turn"}, "harness_notice"),
    ({"role": "assistant", "finish_reason": "interrupt_close"}, "interrupt_close"),
    ({"role": "tool"}, "tool_result"),
])
def test_a_rows_kind_comes_from_its_fields(fields, kind):
    assert row_kind({"role": "user", "content": "x", **fields}) == kind


@pytest.mark.parametrize("column, parts, kind", [
    ("continuation", ["continuation", None], "human"),  # as stored before the join reached the column
    (None, ["wake", "steer"], "human"),
    (None, ["context_note", "client"], "human"),
    (None, ["wake", "context_note"], "harness_notice"),
    (None, ["summary", "review"], "compaction_summary"),  # as the live row says, by its summary flag
])
def test_a_joined_rows_kind_comes_from_its_parts(column, parts, kind):
    first, second = "a.py: 1 new error", "please fix it"
    row = _user(1, f"{first}\n\n{second}", display_metadata={
        "origin_spans": [[parts[0], None, len(first)], [parts[1], None, len(second)]]})
    assert row_kind({**row, "origin": column}) == kind


def _raise_for_uid_2(monkeypatch):
    real = bridge_envelope.row_kind

    def row_kind_of(message):
        if message.get("message_uid") in (uid(2), uid(3)):
            raise ValueError("odd stored row")
        return real(message)

    monkeypatch.setattr(bridge_envelope, "row_kind", row_kind_of)


def _raise_on_the_fork_point(monkeypatch):
    monkeypatch.setattr(bridge_envelope, "_uid_before", MagicMock(side_effect=ValueError("odd fork")))


@pytest.mark.parametrize("break_ids", [_raise_for_uid_2, _raise_on_the_fork_point])
def test_ids_that_cannot_be_read_never_fail_the_turn(lanes, provider, monkeypatch, break_ids):
    """The request goes out as a lane without the feature sends it, and is counted once however many rows failed."""
    provider.replies = [_reply("plain"), _reply("without ids"), _reply("with ids again")]

    def turn(provider_name):
        fork = _agent(provider_name, session_id="C")
        fork._inherited_conversation_id, fork._delegate_depth = "P", 1
        return fork, fork.run_conversation("go on", conversation_history=copy.deepcopy(HISTORY))["final_response"]

    assert turn(PLAIN)[1] == "plain"
    before = skipped_envelopes()
    with monkeypatch.context() as broken:
        break_ids(broken)
        fork, answer = turn(BRIDGE)
    assert answer == "without ids"
    plain, bridge = ({k: v for k, v in r.items() if k != "extra_headers"} for r in provider.requests)
    assert json.dumps(plain, default=str) == json.dumps(bridge, default=str)
    assert ENVELOPE_KEY not in lanes[BRIDGE].seen[-1]
    assert _skips_since(before) == {"error": 1}

    fork.run_conversation("and now", conversation_history=copy.deepcopy(HISTORY))
    assert ENVELOPE_KEY in lanes[BRIDGE].seen[-1]  # one failed request does not cost the next one its envelope


# ── branches ─────────────────────────────────────────────────────────────────────────────────


HISTORY = [_user(1, "U1"), {"role": "assistant", "content": "A1", "message_uid": uid(2)},
           _user(3, "U2"), {"role": "assistant", "content": "A2", "message_uid": uid(4)}]


def _review(parent):
    fork, _rt, _routed = build_cache_parity_fork(parent, {}, max_iterations=4)
    fork._bridge_route_suffix = "review"  # as _run_review_fork marks it
    return fork


def test_a_review_is_a_branch_of_its_parent_for_all_its_requests(lanes, provider):
    parent = _agent(session_id="P")
    _request(parent, [*copy.deepcopy(HISTORY), _user(5, "U3")])
    main = lanes[BRIDGE].seen.pop()[ENVELOPE_KEY]
    assert (main["conversation_id"], main["branch"]["kind"]) == ("P", "main")

    provider.replies = [_reply("", ("call_1", "web_search")), _reply("done"), _reply("done")]
    for fork in (_review(parent), _review(parent)):
        fork.run_conversation("review this", conversation_history=copy.deepcopy(HISTORY))
    first, second, other = _envelopes(lanes, provider)
    for envelope in (first, second, other):
        assert envelope["conversation_id"] == "P" and envelope["purpose"] == "review"
        assert envelope["branch"]["kind"] == "review" and envelope["branch"]["branch_id"].startswith("review-")
        assert envelope["branch"]["parent_conversation_id"] == "P"
        assert envelope["branch"]["parent_message_uid"] == uid(4)
    assert [r["kind"] for r in second["messages"][-3:]] == ["harness_notice", "model", "tool_result"]
    assert second["messages"][:5] == first["messages"]  # the fork's own prompt keeps the uid it was given
    assert first["branch"] == second["branch"] != other["branch"]


def test_each_side_question_is_its_own_branch(lanes, provider):
    parent = _agent(session_id="P")
    provider.replies = [_reply("a"), _reply("b")]
    for history in (HISTORY[:2], HISTORY):
        answer_side_question("why?", copy.deepcopy(history), parent_agent=parent)
    one, two = (e["branch"] for e in _envelopes(lanes, provider))
    assert one["kind"] == two["kind"] == "side_question"
    assert one["branch_id"] != two["branch_id"]
    assert [one["parent_message_uid"], two["parent_message_uid"]] == [uid(2), uid(4)]


def _spawned(**marks):
    agent = _agent(session_id="C")
    agent._inherited_conversation_id = "P"
    for name, value in marks.items():
        setattr(agent, name, value)
    return agent


def test_a_delegated_child_is_its_own_conversation_and_a_forked_one_is_a_branch(lanes, provider):
    messages = [*HISTORY, _user(5, "task")]
    child = _envelope(lanes, _spawned(_delegate_depth=1), messages)
    assert (child["conversation_id"], child["branch"]["kind"], child["purpose"]) == ("C", "main", "delegate")
    assert child["branch"]["parent_conversation_id"] is child["branch"]["parent_message_uid"] is None

    fork = _envelope(lanes, _spawned(_delegate_depth=1, _inherit_mode="fork", _bridge_route_suffix="fork-C"), messages)
    assert fork["conversation_id"] == "P"
    assert fork["branch"] == {"kind": "fork", "branch_id": "C", "parent_conversation_id": "P",
                              "parent_message_uid": uid(4)}

    aux = _envelope(lanes, _spawned(_prompt_cache_fork_tag=PLUGIN_FORK_TASK), messages)["branch"]
    assert aux["kind"] == "aux" and aux["branch_id"].startswith(f"{PLUGIN_FORK_TASK}-")


@pytest.mark.parametrize("marks", [{}, {"_delegate_depth": 1, "_inherit_mode": "fork"}])
def test_an_unknown_agent_with_a_parent_is_never_sent_as_main(lanes, provider, marks):
    before = skipped_envelopes()
    _request(_spawned(**marks), [_user(1, "x")])
    assert ENVELOPE_KEY not in lanes[BRIDGE].seen[-1]
    assert _skips_since(before) == {"unknown_branch": 1}


# ── wires and lanes ──────────────────────────────────────────────────────────────────────────


def test_the_messages_wire_gets_no_envelope_and_is_counted(lanes, provider):
    messages = _compacted_history()
    agent = _agent()
    _envelope(lanes, agent, messages)

    before, asked = skipped_envelopes(), len(lanes[BRIDGE].seen)
    agent.api_mode = "anthropic_messages"
    kwargs = _request(agent, messages)
    assert _skips_since(before) == {"messages_wire": 1} and len(lanes[BRIDGE].seen) == asked
    assert REQUEST_IDENTITY not in json.dumps(kwargs, default=str)


def test_no_request_byte_changes(lanes, provider):
    """The bodies the base commit builds for this history; the bridge lane's differs in nothing."""
    call = {"id": "call_x", "type": "function", "function": {"name": "web_search", "arguments": '{"q":1}'}}
    history = [_compacted_history()[0], _user(2, "first"),
               {"role": "assistant", "content": "", "message_uid": uid(4), "tool_calls": [call],
                "display_metadata": {"reply_call_id": CALL_ID}},
               {"role": "tool", "content": "r1", "tool_call_id": "call_x", "message_uid": uid(5)}, _user(8, "now this")]
    expected = [
        {"role": "system", "content": "Follow the task."},
        {"role": "assistant", "content": "[CONTEXT COMPACTION] earlier work"},
        {"role": "user", "content": "first"},
        {"role": "assistant", "content": "", "tool_calls": [call]},
        {"role": "tool", "content": "r1", "tool_call_id": "call_x"},
        {"role": "user", "content": "now this"},
    ]
    plain, bridge = (_request(_agent(name), copy.deepcopy(history)) for name in (PLAIN, BRIDGE))
    assert json.dumps(plain["messages"]) == json.dumps(bridge["messages"]) == json.dumps(expected)
    assert {k for k in plain if k != "messages"} == {k for k in bridge if k != "messages"}
    assert ENVELOPE_KEY not in lanes[PLAIN].seen[-1]


# ── the call id of a reply ───────────────────────────────────────────────────────────────────


def _reload(db, session_id) -> list[dict]:
    return [m.as_openai_message() for m in db.messages.read_conversation(session_id)]


def test_the_answering_attempts_call_id_survives_a_reload(lanes, provider, tmp_path):
    db = storage_handle(tmp_path)
    agent = _agent(session_id="S", persistence=db)
    provider.replies = [_reply("", ("call_1", "web_search")), _reply("the answer")]
    agent.run_conversation("look this up")
    sent = [r["extra_headers"][relay_headers.CALL_ID_HEADER] for r in provider.requests]
    assert len(set(sent)) == 2

    reloaded = _reload(db, "S")
    assert [reply_call_id(m) for m in reloaded if m["role"] == "assistant"] == sent

    provider.replies = [_reply("more")]
    _agent(session_id="S", persistence=db).run_conversation("go on", conversation_history=reloaded)
    rows = _envelopes(lanes, provider)[-1]["messages"]
    assert [r["call_id"] for r in rows if r["kind"] == "model"] == sent


@pytest.mark.parametrize("cached", [lambda r: r, copy.deepcopy], ids=["same object", "copy"])
def test_a_reply_middleware_took_from_a_cache_has_no_call_id(lanes, provider, tmp_path, monkeypatch, cached):
    db, cache = storage_handle(tmp_path), []

    def execute(request, call, **_):
        if not cache:
            response = call(request)
            cache.append(cached(response))
            return response
        return cache[0]

    monkeypatch.setattr("hermes_cli.middleware.run_llm_execution_middleware", execute)
    agent = _agent(session_id="S", persistence=db)
    provider.replies = [_reply("the answer")]
    agent.run_conversation("one")
    agent.run_conversation("two", conversation_history=_reload(db, "S"))
    [request] = provider.requests
    assert [reply_call_id(m) for m in _reload(db, "S") if m["role"] == "assistant"] == [
        request["extra_headers"][relay_headers.CALL_ID_HEADER], None]


def test_a_streamed_reply_over_http_carries_the_header_it_was_sent_with(lanes, tmp_path, monkeypatch):
    from tests.e2e._stub_openai_bridge import StubBridge

    monkeypatch.setattr("agent.title_generator.maybe_auto_title", lambda *a, **k: None)
    stamped = []
    real = relay_headers.stamp_call_id
    monkeypatch.setattr("agent.chat_completion_helpers.stamp_call_id",
                        lambda agent, kwargs: stamped.append(real(agent, kwargs)))
    db, bridge = storage_handle(tmp_path), StubBridge().start()
    try:
        agent = _agent(session_id="S", persistence=db)
        agent._client_kwargs["base_url"] = agent.base_url = bridge.base_url
        agent._replace_primary_openai_client(reason="test")
        agent.run_conversation("hello")
        [body] = bridge.bodies
        assert body["stream"] is True and ENVELOPE_KEY not in body
        [reply] = [m for m in _reload(db, "S") if m["role"] == "assistant"]
        assert [reply_call_id(reply)] == stamped
    finally:
        bridge.stop()
