"""prompt.submit ``tool_meta``: one dispatch's turn token, bound around THAT run only (t_4e84f868).

Design t_cf42f331 v2 rules R1/R3/R5 and the operator's rule A:
- the value is an argument of one dispatch (default None), bound in a ContextVar around the run in an outer
  try/finally that restores the prior value; it is never stored on or read from the session;
- every automatic run (goal continuation, notices, heartbeat, /loop, auto-continue, recovery) binds None;
- rule A: busy admission is unchanged; a token-bearing submit that is queued/merged/deduped/steered/redirected
  runs with None and one debug line says ``ambiguous`` (without the token);
- the field is declared in the params contract (an undeclared key answers 4000) and advertised as
  ``turn_tool_meta`` on session payloads.
"""
from __future__ import annotations

import logging
import threading
import types

import pytest

from tools.mcp_turn_meta import TURN_TOOL_META
from tui_gateway import server

TURN_ID = "turn-fixture-cccc-dddd"
META = {"clanker/turn": TURN_ID}


class _InlineThread:
    def __init__(self, target=None, daemon=None, args=(), kwargs=None, name=None):
        self._target, self._args, self._kwargs = target, args, kwargs or {}

    def start(self):
        if self._target is not None:
            self._target(*self._args, **self._kwargs)

    def is_alive(self):
        return False

    def join(self, timeout=None):
        return None


def _session(agent=None, **extra):
    return {
        "agent": agent if agent is not None else types.SimpleNamespace(),
        "session_key": "gw-session-key", "history": [], "history_lock": threading.Lock(), "history_version": 0,
        "running": False, "attached_images": [], "image_counter": 0, "cols": 80, "slash_worker": None,
        "show_reasoning": False, "tool_progress_mode": "all", "inflight_turn": None, "transport": None,
        **extra,
    }


@pytest.fixture()
def turn_env(monkeypatch, tmp_path):
    monkeypatch.setattr(server.threading, "Thread", _InlineThread)
    monkeypatch.setattr(server, "_emit", lambda *a, **k: None)
    monkeypatch.setattr(server, "_wire_callbacks", lambda sid: None)
    monkeypatch.setattr(server, "_sync_agent_model_with_config", lambda sid, session: None)
    monkeypatch.setattr(server, "_session_cwd", lambda session: str(tmp_path))
    monkeypatch.setattr(server, "_register_session_cwd", lambda session: None)
    monkeypatch.setattr(server, "_tts_stream_begin", lambda: None)
    monkeypatch.setattr(server, "_sync_session_key_after_compress", lambda *a, **k: None)
    monkeypatch.setattr(server, "_get_usage", lambda agent: {})


def _recording_agent(runs: list, raise_exc: Exception | None = None):
    agent = types.SimpleNamespace(session_id="agent-sid", ephemeral_system_prompt=None, clear_interrupt=lambda: None)

    def run_conversation(user_message, **kwargs):
        value = TURN_TOOL_META.get()
        runs.append((user_message, dict(value) if value is not None else None))
        if raise_exc is not None:
            raise raise_exc
        return {"final_response": "pong"}

    agent.run_conversation = run_conversation
    return agent


def _no_token_on(session):
    return TURN_ID not in repr({k: v for k, v in session.items() if k != "agent"})


# ── R1: the run binds its own argument, None included, and restores the prior value ──────────────────


class TestRunBinding:
    def test_run_sees_its_own_token_and_the_prior_value_is_restored(self, turn_env):
        runs: list = []
        session = _session(agent=_recording_agent(runs), running=True)
        outer = TURN_TOOL_META.set({"clanker/turn": "outer"})
        try:
            server._run_prompt_submit("rid", "sid", session, "go", tool_meta=server._turn_tool_meta(META))
            assert runs == [("go", META)]
            assert TURN_TOOL_META.get() == {"clanker/turn": "outer"}
        finally:
            TURN_TOOL_META.reset(outer)
        assert _no_token_on(session)

    def test_automatic_run_binds_none_over_an_inherited_token(self, turn_env):
        """Goal continuation, notices, heartbeat, /loop, auto-continue and recovery enter
        ``_run_prompt_submit`` without ``tool_meta``: a context copied from a token run must not leak in."""
        runs: list = []
        session = _session(agent=_recording_agent(runs), running=True)
        outer = TURN_TOOL_META.set(server._turn_tool_meta(META))
        try:
            server._run_prompt_submit("rid", "sid", session, "[goal continuation]")
            assert TURN_TOOL_META.get() == META
        finally:
            TURN_TOOL_META.reset(outer)
        assert runs == [("[goal continuation]", None)]

    def test_revoked_at_turn_exit_for_a_worker_that_outlives_the_run(self, turn_env):
        """Point 6 (outside read): a timeout-abandoned tool worker keeps a copied context; once the turn
        exits, a NEW call from it carries no token."""
        import contextvars

        from tools.mcp_turn_meta import forward_meta_for_server

        runs: list = []
        abandoned = []
        agent = _recording_agent(runs)
        record = agent.run_conversation

        def run_conversation(user_message, **kwargs):
            abandoned.append(contextvars.copy_context())  # what a pool worker holds
            assert abandoned[0].run(forward_meta_for_server, True, True) is not None  # live during the turn
            return record(user_message, **kwargs)

        agent.run_conversation = run_conversation
        session = _session(agent=agent, running=True)
        server._run_prompt_submit("rid", "sid", session, "go", tool_meta=server._turn_tool_meta(META))
        assert runs == [("go", META)]
        assert abandoned[0].run(forward_meta_for_server, True, True) is None

    def test_reset_when_the_turn_raises(self, turn_env):
        runs: list = []
        session = _session(agent=_recording_agent(runs, RuntimeError("provider down")), running=True)
        server._run_prompt_submit("rid", "sid", session, "go", tool_meta=server._turn_tool_meta(META))
        assert runs == [("go", META)]
        assert TURN_TOOL_META.get() is None

    def test_reset_when_turn_setup_raises(self, turn_env, monkeypatch):
        """The bind wraps the whole body: a failure before the agent runs (marker / input prep) still resets."""
        def boom(*a, **k):
            raise RuntimeError("marker store down")

        monkeypatch.setattr(server, "_record_turn_marker", boom)
        session = _session(agent=_recording_agent([]), running=True)
        with pytest.raises(RuntimeError):
            server._run_prompt_submit("rid", "sid", session, "go", tool_meta=server._turn_tool_meta(META))
        assert TURN_TOOL_META.get() is None

    def test_live_copies_carry_the_keyword(self):
        """The fleet overrides in server.py shadow the split-module copies; the edit must be on the live ones."""
        import inspect

        for name in ("_run_prompt_submit", "_compute_host_turn_frame", "_submit_prompt_to_compute_host",
                     "_run_after_agent_ready"):
            fn = getattr(server, name)
            assert fn.__module__ == "tui_gateway.server", name
            assert "tool_meta" in inspect.signature(fn).parameters, name


# ── idle prompt.submit (inline): the submit's own run carries the token; the session never does ──────


@pytest.fixture
def idle(turn_env, monkeypatch):
    runs: list = []
    session = _session(agent=_recording_agent(runs))
    session["agent_ready"] = threading.Event()
    session["agent_ready"].set()
    server._sessions["idle-sid"] = session
    monkeypatch.setattr(server, "_wait_agent_for_prompt", lambda *a, **k: None)
    monkeypatch.setattr(server, "_persist_session_row_for_submit", lambda *a, **k: None)
    monkeypatch.setattr(server, "_restart_completed_failed_agent_build", lambda *a, **k: True)
    monkeypatch.setattr(server, "_ensure_session_db_row", lambda _s: None)
    yield session, runs
    server._sessions.pop("idle-sid", None)


def _submit_rpc(sid, **params):
    return server.handle_request(
        {"id": "submit", "method": "prompt.submit", "params": {"session_id": sid, "text": "kitchen lights on",
                                                                **params}})


class TestIdleSubmit:
    def test_token_reaches_the_run_and_not_the_session(self, idle, caplog):
        session, runs = idle
        with caplog.at_level(logging.DEBUG):
            resp = _submit_rpc("idle-sid", tool_meta=META)
        assert resp["result"]["status"] == "streaming", resp
        assert runs == [("kitchen lights on", META)]
        assert _no_token_on(session)
        assert TURN_ID not in caplog.text
        assert TURN_TOOL_META.get() is None

    def test_no_tool_meta_runs_with_none(self, idle):
        _session_, runs = idle
        _submit_rpc("idle-sid")
        assert runs == [("kitchen lights on", None)]

    def test_malformed_tool_meta_is_accepted_and_dropped(self, idle, caplog):
        _session_, runs = idle
        bad = {"clanker/turn": TURN_ID, "Not A Key": TURN_ID}
        with caplog.at_level(logging.DEBUG):
            resp = _submit_rpc("idle-sid", tool_meta=bad)
        assert resp["result"]["status"] == "streaming"
        assert runs == [("kitchen lights on", None)]
        assert TURN_ID not in caplog.text


# ── rule A: busy admission unchanged; a token-bearing busy submit runs with None ─────────────────────


@pytest.fixture
def busy(turn_env):
    runs: list = []
    agent = _recording_agent(runs)
    session = _session(agent=agent, running=True)
    session["inflight_turn"] = {"user": "kitchen lights on", "assistant": "", "streaming": True, "error": ""}
    server._sessions["busy-sid"] = session
    yield session, runs, agent
    server._sessions.pop("busy-sid", None)


def _drain_all(session):
    for _ in range(4):
        with session["history_lock"]:
            session["running"] = False
        if not session.get("queued_prompt"):
            return
        server._drain_queued_prompt("rid", "busy-sid", session)


def _busy_submit(text, **params):
    return server._methods["prompt.submit"]("r1", {"session_id": "busy-sid", "text": text, **params})


def _queue_state(session):
    def strip(env):
        return None if env is None else {k: v for k, v in env.items() if k not in ("transport",)}
    return strip(session.get("queued_prompt")), [strip(e) for e in session.get("queued_prompts") or []]


class TestBusyRuleA:
    def test_merged_token_submits_run_with_none(self, busy, caplog):
        session, runs, _ = busy
        with caplog.at_level(logging.DEBUG):
            _busy_submit("A", queued=True, tool_meta=META)
            _busy_submit("B", queued=True, tool_meta={"clanker/turn": "turn-fixture-tok-b"})
        assert "tool_meta ambiguous: busy admission (queued)" in caplog.text
        assert TURN_ID not in caplog.text
        assert _no_token_on(session)
        _drain_all(session)
        assert runs == [("A\n\nB", None)]  # merged exactly as before; the merged run carries no token

    def test_single_queued_token_submit_runs_with_none(self, busy):
        session, runs, _ = busy
        _busy_submit("A", queued=True, tool_meta=META)
        _drain_all(session)
        assert runs == [("A", None)]

    @pytest.mark.parametrize("mode, method, status", [("steer", "steer", "steered"),
                                                      ("interrupt", "redirect", "redirected")])
    def test_steered_or_redirected_token_submit_binds_nothing(self, busy, monkeypatch, caplog, mode, method,
                                                              status):
        session, runs, agent = busy
        seen = []
        setattr(agent, method, lambda text: seen.append((text, TURN_TOOL_META.get())) or True)
        agent._supports_active_turn_redirect = True
        monkeypatch.setattr(server, "_load_busy_input_mode", lambda: mode)
        with caplog.at_level(logging.DEBUG):
            resp = _busy_submit("make it blue", tool_meta=META)
        assert resp["result"]["status"] == status
        assert seen == [("make it blue", None)]
        assert f"tool_meta ambiguous: busy admission ({status})" in caplog.text
        assert TURN_ID not in caplog.text and _no_token_on(session)

    def test_dedup_of_live_text_unchanged(self, busy, monkeypatch, caplog):
        session, runs, _ = busy
        monkeypatch.setattr(server, "_load_busy_input_mode", lambda: "queue")
        with caplog.at_level(logging.DEBUG):
            resp = _busy_submit("kitchen lights on", tool_meta=META)
        assert resp["result"]["status"] == "queued"
        assert session.get("queued_prompt") is None  # dropped as a self-duplicate, exactly as before
        assert "tool_meta ambiguous" in caplog.text

    @pytest.mark.parametrize("mode", ["queue", "steer", "interrupt"])
    def test_admission_identical_with_and_without_tool_meta(self, turn_env, monkeypatch, mode):
        outcomes = []
        for extra in ({}, {"tool_meta": META}):
            runs: list = []
            agent = _recording_agent(runs)
            agent.steer = lambda text: text.startswith("steer")
            agent.redirect = lambda text: text.startswith("steer")
            agent._supports_active_turn_redirect = True
            agent.interrupt = lambda *a, **k: None
            session = _session(agent=agent, running=True)
            session["inflight_turn"] = {"user": "live", "assistant": "", "streaming": True, "error": ""}
            server._sessions["busy-sid"] = session
            monkeypatch.setattr(server, "_load_busy_input_mode", lambda: mode)
            monkeypatch.setattr(server, "_interrupt_busy_session", lambda *a, **k: None)
            try:
                statuses = [_busy_submit(t, **extra)["result"].get("status")
                            for t in ("steer this", "next one", "live", "and another")]
                queue = _queue_state(session)
                _drain_all(session)
            finally:
                server._sessions.pop("busy-sid", None)
            outcomes.append((statuses, queue, runs))
        assert outcomes[0] == outcomes[1]


class TestCorrectionAppliedToTheRunningTurn:
    """Prism ba2e7365010d: a steer leaves the running turn's binding in place, so the correction would ride
    the ORIGINAL token. Once the agent applies it, the run's later MCP calls carry none (rule A)."""

    def test_steer_applied_mid_run_drops_the_runs_token(self, idle, monkeypatch):
        from agent.interrupt_control import InterruptControlMixin
        from tools.mcp_turn_meta import forward_meta_for_server

        session, _runs = idle
        agent = type("Agent", (InterruptControlMixin,), {})()
        agent.session_id, agent.ephemeral_system_prompt = "agent-sid", None
        session["agent"] = agent
        monkeypatch.setattr(server, "_load_busy_input_mode", lambda: "steer")
        seen = {}

        def run_conversation(user_message, **kwargs):
            seen["before"] = forward_meta_for_server(True, True)
            resp = server._methods["prompt.submit"](
                "r2", {"session_id": "idle-sid", "text": "make it blue", "tool_meta": {"clanker/turn": "turn-fixture-tok-b"}})
            seen["status"] = resp["result"]["status"]
            seen["accepted"] = forward_meta_for_server(True, True)
            seen["drained"] = agent._drain_pending_steer()  # the loop applies the correction
            seen["after"] = forward_meta_for_server(True, True)
            return {"final_response": "pong"}

        agent.run_conversation = run_conversation
        agent.clear_interrupt = lambda *a, **k: None
        _submit_rpc("idle-sid", tool_meta=META)
        assert seen["status"] == "steered", seen
        assert seen["before"] == META and seen["accepted"] == META  # not applied yet: still the original's
        assert seen["drained"] == "make it blue"
        assert seen["after"] is None  # neither A nor B once the correction is in the turn


# ── R3: contract and capability ──────────────────────────────────────────────────────────────────────


class TestContract:
    def test_declared_field_is_accepted(self):
        from tui_gateway.contracts import registry

        contract = registry.METHODS["prompt.submit"]
        params, problem = registry.validate_params(contract, {"session_id": "s", "text": "t", "tool_meta": META})
        assert problem is None

    def test_an_undeclared_key_still_answers_4000(self):
        """What an older gateway (field not declared) answers; the brain therefore sends it only to a session
        that advertised ``turn_tool_meta``."""
        resp = server.handle_request({"id": "x", "method": "prompt.submit",
                                      "params": {"session_id": "s", "text": "t", "tool_meta_v2": META}})
        assert resp["error"]["code"] == 4000
        assert TURN_ID not in str(resp)

    def test_advertised_on_info_resume_and_fallback(self):
        agent = types.SimpleNamespace(model="m", provider="p", session_id="k")
        assert server._session_info(agent, _session(agent=agent))["turn_tool_meta"] is True
        assert server._lazy_resume_info("/tmp")["turn_tool_meta"] is True
        unbuilt = _session()
        unbuilt["agent"] = None
        assert server._fallback_session_info(unbuilt)["turn_tool_meta"] is True

    def test_advertised_by_a_session_create_rpc(self, monkeypatch):
        monkeypatch.setattr(server, "_schedule_agent_build", lambda _sid: None)
        monkeypatch.setattr(server, "_schedule_session_cap_enforcement", lambda: None)
        created = server._methods["session.create"]("rid-create", {"cols": 80})
        try:
            assert created["result"]["info"]["turn_tool_meta"] is True
        finally:
            server._sessions.pop(created["result"]["session_id"], None)


# ── compute host: the frame carries it, the resume seed does not, the child binds the frame value ─────


class _FakeSupervisor:
    def __init__(self):
        self.frames = []

    def submit_turn(self, frame, *, on_complete=None):
        self.frames.append(frame)
        return frame["request_id"]


class TestComputeHost:
    @pytest.fixture
    def isolated(self, monkeypatch):
        sup = _FakeSupervisor()
        session = _session()
        session["agent"] = None
        session["agent_ready"] = threading.Event()
        server._sessions["iso-sid"] = session
        monkeypatch.setattr(server, "_load_cfg", lambda: {"dashboard": {"turn_isolation": True}})
        monkeypatch.setattr(server, "_get_compute_host_supervisor", lambda _cfg=None: sup)
        monkeypatch.setattr(server, "_ensure_session_db_row", lambda _s: None)
        monkeypatch.setattr(server, "_persist_branch_seed", lambda _s: None)
        yield sup, session
        server._sessions.pop("iso-sid", None)
        server._compute_host_inflight_turns.pop("iso-sid", None)

    def test_frame_carries_it_seed_and_session_do_not(self, isolated):
        sup, session = isolated
        resp = _submit_rpc("iso-sid", tool_meta=META)
        assert resp["result"]["turn_isolation"] is True
        assert sup.frames[0]["tool_meta"] == META
        assert "tool_meta" not in server._compute_host_inflight_turns["iso-sid"]
        assert _no_token_on(session)

    def test_frame_without_it_has_no_key(self, isolated):
        sup, _ = isolated
        _submit_rpc("iso-sid")
        assert "tool_meta" not in sup.frames[0]

    @staticmethod
    def _run_in_child(monkeypatch, frame, child_session):
        from tui_gateway.compute_host import ComputeHost

        emitted = []
        host = ComputeHost(heartbeat_secs=0)
        monkeypatch.setattr(host, "emit", emitted.append)
        monkeypatch.setattr(server, "_ensure_session_db_row", lambda _s: None)
        monkeypatch.setattr(server, "_persist_branch_seed", lambda _s: None)
        monkeypatch.setattr(server, "_session_info", lambda *a, **k: {})
        server._sessions[frame["sid"]] = child_session
        try:
            host._run_real_turn(frame)
        finally:
            server._sessions.pop(frame["sid"], None)
        return emitted

    @pytest.mark.parametrize("value, expected", [(META, META), (None, None)])
    def test_child_binds_the_frame_value(self, turn_env, monkeypatch, value, expected):
        runs: list = []
        child = _session(agent=_recording_agent(runs))
        frame = {"type": "turn.start", "sid": "child-sid", "request_id": "r1", "session_key": "gw-session-key",
                 "text": "go", **({"tool_meta": value} if value else {})}
        emitted = self._run_in_child(monkeypatch, frame, child)
        assert [f["type"] for f in emitted][-1] == "turn.end", emitted
        assert runs == [("go", expected)]
        assert _no_token_on(child)
