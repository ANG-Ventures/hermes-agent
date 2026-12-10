"""t_6561e4ed: values scripts/op-cached-read served this session are masked in the model's final reply as
stored at turn end (and so the non-streamed send) and in gateway file-log lines formatted on the listener
thread. Live streamed messages are never rewritten (Apollo scope cut, Prism round 1 on #832).

Same per-session set and marker as t_14d686fc (agent/secret_served.py); one switch,
``security.redact_served_in_replies_and_logs``, default on.
"""

import functools
import json
import logging
import os
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from agent import secret_served
from agent.secret_served import MASK

SID = "20261209_170000_abcdef"
VALUE = "BerryHex42"
REPLY = f"Your recovery code is {VALUE}"


@pytest.fixture
def fleet(tmp_path, monkeypatch):
    root = tmp_path / "fleet"
    (root / "state" / "secret-served").mkdir(parents=True)
    (root / "secrets" / "op-cache").mkdir(parents=True)
    (root / "profiles" / "worker").mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(root / "profiles" / "worker"))
    monkeypatch.setenv("HERMES_SESSION_ID", SID)
    monkeypatch.delenv("HERMES_SESSION_KEY", raising=False)
    monkeypatch.delenv("OP_CACHE_DIR", raising=False)
    secret_served.clear_served_values()
    yield root
    secret_served.clear_served_values()


_TICK = [0]


def _serve(root, value, cls="recovery", name=None, sid=SID):
    name = name or f"rec{_TICK[0]}.json"
    rec = root / "secrets" / "op-cache" / name
    rec.write_text(json.dumps({"ref": "op://v/i/f", "value": value, "fetched_at": time.time()}))
    p = root / "state" / "secret-served" / f"{sid}.jsonl"
    with open(p, "a") as f:
        f.write(json.dumps({"cache_file": name, "class": cls, "ts": int(time.time())}) + "\n")
    _TICK[0] += 1
    st = os.stat(p)
    os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns + _TICK[0] * 1_000_000_000))


def _switch(monkeypatch, value):
    import hermes_cli.config as cfg
    monkeypatch.setattr(cfg, "load_config_readonly",
                        lambda: {"security": {} if value is None else {"redact_served_in_replies_and_logs": value}})


# ── 1. the model's own reply ─────────────────────────────────────────────────


def _fake_completion(text):
    def create(**kwargs):
        msg = SimpleNamespace(content=text, tool_calls=None, reasoning=None)
        return SimpleNamespace(
            choices=[SimpleNamespace(message=msg, finish_reason="stop")],
            usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5, total_tokens=15), model="fake/model",
        )
    return create


@pytest.fixture
def db_agent(fleet, monkeypatch):
    from run_agent import AIAgent
    from hermes_state import SessionDB
    home = fleet / "profiles" / "worker"
    db = SessionDB(db_path=home / "state.db")
    with (
        patch("model_tools.get_tool_definitions", return_value=[]),
        patch("model_tools.check_toolset_requirements", return_value={}),
        patch("agent.process_bootstrap.OpenAI"),
    ):
        agent = AIAgent(
            api_key="test-key-1234567890", base_url="https://openrouter.ai/api/v1", model="fake/model",
            quiet_mode=True, skip_context_files=True, skip_memory=True, platform="cli",
            session_id=SID, session_db=db,
        )
    agent.client = MagicMock()
    return agent, db


def _stored(db):
    return [r["content"] for r in db.get_messages(SID) if r["role"] == "assistant"]


def test_non_streamed_reply_is_masked_in_the_stored_row_and_the_returned_text(fleet, db_agent):
    """Prism repro: the value was served, the provider returns it in the reply; neither the session row nor
    the text handed to the platform keeps it."""
    agent, db = db_agent
    _serve(fleet, VALUE)
    agent.client.chat.completions.create = _fake_completion(REPLY)

    result = agent.run_conversation("what is my recovery code")

    assert result["final_response"] == f"Your recovery code is {MASK}"
    assert _stored(db) == [result["final_response"]]
    last = next(m for m in reversed(result["messages"]) if m.get("role") == "assistant")
    assert last["content"] == result["final_response"]
    # Not a plugin "transform": that flag makes the gateway re-send a streamed reply.
    assert result["response_transformed"] is False and result["pre_transform_response"] is None


def test_streamed_reply_split_across_chunks_is_masked_in_the_stored_row(fleet, db_agent):
    """The value arrives split over two deltas, both already handed to the platform (not recalled on any
    platform); the stored row is masked."""
    from tests.run_agent._run_agent_helpers import _make_chunk
    agent, db = db_agent
    _serve(fleet, VALUE)
    deltas = []
    agent.stream_delta_callback = deltas.append
    chunks = [_make_chunk(content="Your recovery code is Berry"), _make_chunk(content="Hex42"),
              _make_chunk(finish_reason="stop")]
    agent.client.chat.completions.create = lambda **kw: iter(chunks) if kw.get("stream") else _fake_completion(REPLY)()

    result = agent.run_conversation("what is my recovery code")

    assert "Hex42" in deltas and not any(VALUE in d for d in deltas)  # split: no single delta holds it
    assert _stored(db) == [f"Your recovery code is {MASK}"]
    # Live streamed messages are never touched: the text handed back is what was streamed, so the gateway's
    # delivered-final check matches and neither edits nor re-sends the message (Apollo scope cut, #832).
    assert result["final_response"] == "".join(deltas) == REPLY
    assert result["response_transformed"] is False


def test_interrupted_reply_is_masked(fleet, db_agent, monkeypatch):
    """Prism 582bee094adc: an interrupt skips the output hook; the served mask still applies to the
    text that is persisted. The interrupt lands right before finish_text_response's hook guard."""
    import agent.turn_final_response as tfr
    agent, db = db_agent
    _serve(fleet, VALUE)
    agent.client.chat.completions.create = _fake_completion(REPLY)
    real_gates = tfr.apply_stop_gates

    def gates(a, *args, **kw):
        out = real_gates(a, *args, **kw)
        a._interrupt_requested = True
        return out
    monkeypatch.setattr(tfr, "apply_stop_gates", gates)
    import agent.conversation_loop as cl
    verdicts = []
    real_finish = cl.finish_text_response

    @functools.wraps(real_finish)  # _run_phase binds loop state by the phase's signature
    def finish(*args, **kw):
        v = real_finish(*args, **kw)
        verdicts.append(v.final_response)
        return v
    monkeypatch.setattr(cl, "finish_text_response", finish)

    result = agent.run_conversation("what is my recovery code")

    assert verdicts and all(VALUE not in (v or "") for v in verdicts)  # Prism repro: finish_text_response's output
    assert _stored(db), "the interrupted reply was persisted"
    assert not any(VALUE in (c or "") for c in _stored(db))
    assert VALUE not in (result.get("final_response") or "")
    assert not any(VALUE in str(m.get("content") or "") for m in result["messages"] if m.get("role") == "assistant")


def test_reply_uses_the_turns_own_session_not_process_state(fleet, db_agent, monkeypatch):
    """Apollo item 3: the set is looked up by the ids on the turn (agent), never by env/current context.
    Process state names another session (served); the turn's own gateway key was served nothing."""
    agent, db = db_agent
    agent._gateway_session_key = "agent:job:dm:1"
    _serve(fleet, VALUE, sid="some_other_session")
    monkeypatch.setenv("HERMES_SESSION_KEY", "some_other_session")
    agent.client.chat.completions.create = _fake_completion(REPLY)
    assert agent.run_conversation("q")["final_response"] == REPLY
    secret_served.clear_served_values()
    _serve(fleet, VALUE, sid="agent_job_dm_1")  # served to the turn's own key; process state still the other
    monkeypatch.setenv("HERMES_SESSION_KEY", "nothing_served_here")
    assert agent.run_conversation("q2")["final_response"] == f"Your recovery code is {MASK}"


def test_reply_without_a_served_value_is_byte_identical(fleet):
    _serve(fleet, VALUE)
    from agent.redact_cards import mask_reply_text
    text = "Nothing secret here: Berry and Hex are words, 42 a number."
    assert secret_served.redact_served_in_reply(text) is text
    assert mask_reply_text(text) == text


def test_session_with_no_served_values_does_one_lookup(fleet, monkeypatch):
    calls = []
    real = secret_served._collect
    monkeypatch.setattr(secret_served, "_collect", lambda kind, ids=None: calls.append(kind) or real(kind, ids))
    monkeypatch.setattr(secret_served, "_switch_on", lambda home="": pytest.fail("switch read with no values"))
    text = "a reply with no served values in a session that was served nothing"
    assert secret_served.redact_served_in_reply(text) is text
    assert calls == ["reply"]


def test_values_under_six_characters_are_not_masked_in_replies(fleet):
    _serve(fleet, "4821")
    _serve(fleet, "ab12c")
    text = "Order 4821 shipped; ref ab12c."
    assert secret_served.redact_served_in_reply(text) is text


def test_notes_tokens_are_left_out_of_replies_but_the_whole_note_is_masked(fleet):
    """Measured: tokens of a free-text note are ordinary words (1,973 of 50,610 replies over 7 days)."""
    note = "Account recovery: question answer Wombat-77"
    _serve(fleet, note, cls="notes")
    _serve(fleet, "k7Qp2xRa m3Vt9LzB", cls="otp")
    out = secret_served.redact_served_in_reply(f"The account recovery steps. Code m3Vt9LzB. Note: {note}")
    assert out == f"The account recovery steps. Code {MASK}. Note: {MASK}"
    # The tool-result set (t_14d686fc) is unchanged: it still has the note's tokens.
    assert "recovery:" in secret_served.served_values()


@pytest.mark.parametrize("value, masked", [(None, True), (True, True), (False, False), ("off", False)])
def test_switch_turns_off_replies_and_logs(fleet, monkeypatch, value, masked):
    _switch(monkeypatch, value)
    _serve(fleet, VALUE)
    out = secret_served.redact_served_in_reply(REPLY)
    assert (VALUE not in out) is masked
    secret_served.served_values()
    assert (VALUE not in secret_served.redact_served_in_log(REPLY, (SID,))) is masked


def test_switch_default_is_on_in_config_defaults():
    from hermes_cli.config_defaults import DEFAULT_CONFIG
    assert DEFAULT_CONFIG["security"]["redact_served_in_replies_and_logs"] is True


# ── 2. gateway file-log lines formatted on the listener thread ───────────────


def test_listener_thread_log_line_is_masked_with_the_records_session(fleet, monkeypatch):
    """Prism repro (c4780ca1793b): the gateway formats file-log lines on the QueueListener thread, where no
    session context exists. The record carries the session key, so the formatter finds the set."""
    import gateway.session_context as ctx
    from agent.redact import RedactingFormatter
    monkeypatch.delenv("HERMES_SESSION_ID", raising=False)
    key = "agent:main:discord:dm:1234"
    tokens = ctx.set_session_vars(session_key=key)
    try:
        _serve(fleet, VALUE, sid="agent_main_discord_dm_1234")
        assert VALUE not in secret_served.redact_served_values(REPLY)  # loaded on the agent thread
        record = logging.getLogRecordFactory()("gateway.run", logging.INFO, __file__, 1, "reply: %s", (REPLY,), None)
    finally:
        ctx.clear_session_vars(tokens)
    out = {}
    fmt = RedactingFormatter("%(message)s")
    t = threading.Thread(target=lambda: out.setdefault("line", fmt.format(record)))
    t.start()
    t.join()
    assert out["line"] == f"reply: Your recovery code is {MASK}"


def test_log_record_carries_no_ids_while_nothing_was_served(fleet):
    record = logging.getLogRecordFactory()("gateway.run", logging.INFO, __file__, 1, "x", (), None)
    assert not hasattr(record, "hermes_session_ids")
    assert secret_served.redact_served_in_log("some log line text", ("anything",)) == "some log line text"


def test_log_switch_is_read_from_the_emitting_profile_two_profiles_one_process(fleet, monkeypatch):
    """Prism 9bdb1649f24a / a7ce970155eb: the listener's own profile has the switch off, the emitting job
    profile has it on; the line is masked by the job profile's switch (and the converse is not)."""
    import gateway.session_context as ctx
    from agent.redact import RedactingFormatter
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override
    default = fleet / "profiles" / "worker"
    job = fleet / "profiles" / "job"
    job.mkdir()
    (default / "config.yaml").write_text("security:\n  redact_served_in_replies_and_logs: false\n")
    (job / "config.yaml").write_text("security:\n  redact_served_in_replies_and_logs: true\n")
    monkeypatch.delenv("HERMES_SESSION_ID", raising=False)

    def record_from(home, key):
        tok = set_hermes_home_override(str(home))
        tokens = ctx.set_session_vars(session_key=key)
        try:
            assert VALUE not in secret_served.redact_served_values(REPLY)  # loads that session's set
            return logging.getLogRecordFactory()("gateway.run", logging.INFO, __file__, 1, "r: %s", (REPLY,), None)
        finally:
            ctx.clear_session_vars(tokens)
            reset_hermes_home_override(tok)

    _serve(fleet, VALUE, sid="job_sess")
    _serve(fleet, VALUE, sid="default_sess")
    job_rec = record_from(job, "job_sess")
    default_rec = record_from(default, "default_sess")
    fmt = RedactingFormatter("%(message)s")
    out = {}

    def listener():  # runs in the default (listener) profile, switch off there
        out["job"] = fmt.format(job_rec)
        out["default"] = fmt.format(default_rec)
    t = threading.Thread(target=listener)
    t.start()
    t.join()
    assert out["job"] == f"r: Your recovery code is {MASK}"
    assert VALUE in out["default"]
