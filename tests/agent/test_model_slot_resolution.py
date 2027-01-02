"""Slot aliases P2 (t_df66be3d): a seat configured with a slot name (``sol``) runs on the
slot's current id for every lookup and on the wire, and follows a re-rendered view per turn.

Measured on the Studio runtime before this change: get_model_context_length("sol", provider="cpa")
returned the 256,000 unknown-model fallback and no price, while "gpt-6.2-sol" returned 1,050,000
and $2/$10. A slot-configured seat compressed at a quarter of its window and booked $0.
"""
import json
import os
from unittest.mock import MagicMock, patch

import pytest

from run_agent import AIAgent
from hermes_cli.model_registry import slot_resolve

SOL_ID = "gpt-6.2-sol"
NEXT_SOL_ID = "gpt-6.3-sol"


def _write_view(root, slots, *, flat=False):
    body = dict(slots) if flat else {"_generated": "test", "rendered_from": "abc123", "slots": dict(slots)}
    path = root / "config" / "model-slots.json"
    path.write_text(json.dumps(body), encoding="utf-8")
    # Same-size rewrites inside one mtime tick must still be seen: bump the mtime explicitly.
    st = path.stat()
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))


@pytest.fixture
def home(tmp_path, monkeypatch):
    root = tmp_path / "vhome"
    (root / "config").mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(root))
    # Offline models.dev: the live registry lists gpt-6.2-sol under several providers with
    # different windows (vivgrid 1,000,000, cortecs 1,050,000), and its provider order decides
    # what a provider-only lookup returns. The seat's base_url lookup never reads it.
    monkeypatch.setattr("agent.models_dev.fetch_models_dev", lambda *args, **kwargs: {})
    _write_view(root, {"sol": SOL_ID, "opus": "claude-opus-5-5"})
    return root


# ── resolver ──────────────────────────────────────────────────────────────────

def test_slot_resolves_to_id(home):
    assert slot_resolve("sol") == (SOL_ID, "sol")


def test_lane_prefix_kept(home):
    assert slot_resolve("cpa/sol") == (f"cpa/{SOL_ID}", "cpa/sol")


def test_flat_view_shape_accepted(home):
    _write_view(home, {"sol": SOL_ID, "rendered_from": "abc"}, flat=True)
    assert slot_resolve("sol") == (SOL_ID, "sol")
    assert slot_resolve("rendered_from") == ("rendered_from", None)


def test_literal_id_untouched(home):
    assert slot_resolve(SOL_ID) == (SOL_ID, None)
    assert slot_resolve("claude-fable-5-2") == ("claude-fable-5-2", None)


def test_missing_view_passes_through(home):
    (home / "config" / "model-slots.json").unlink()
    assert slot_resolve("sol") == ("sol", None)


def test_unreadable_view_passes_through(home):
    (home / "config" / "model-slots.json").write_text("{not json", encoding="utf-8")
    assert slot_resolve("sol") == ("sol", None)


def test_rerendered_view_seen_without_reload(home):
    assert slot_resolve("sol")[0] == SOL_ID
    _write_view(home, {"sol": NEXT_SOL_ID, "opus": "claude-opus-5-5"})
    assert slot_resolve("sol")[0] == NEXT_SOL_ID


def test_same_size_rewrite_with_equal_mtime_is_seen(home):
    """t_e3bf4921: an in-place rewrite of equal size whose mtime lands on the old value (one
    coarse timestamp tick, or a writer that keeps mtime) must not serve the old view."""
    path = home / "config" / "model-slots.json"
    assert slot_resolve("sol")[0] == SOL_ID
    old = path.stat()
    path.write_text(path.read_text(encoding="utf-8").replace(SOL_ID, NEXT_SOL_ID), encoding="utf-8")
    os.utime(path, ns=(old.st_atime_ns, old.st_mtime_ns))
    assert path.stat().st_size == old.st_size
    assert slot_resolve("sol")[0] == NEXT_SOL_ID


def _coarse_stat(monkeypatch, path, **fixed):
    """Serve ``path``'s stat with ``fixed`` fields pinned: a filesystem whose timestamps did not
    move between two writes (ZFS on 6.12 keeps mtime and ctime equal for ~98% of back-to-back
    in-place rewrites, measured on a ZFS host)."""
    import pathlib

    real = pathlib.Path.stat

    def stat(self, *args, **kwargs):
        st = real(self, *args, **kwargs)
        if str(self) != str(path):
            return st
        values = list(st)
        values[1], values[8], values[9] = fixed["ino"], fixed["mtime"] // 10**9, fixed["ctime"] // 10**9
        out = os.stat_result(values, {"st_mtime_ns": fixed["mtime"], "st_ctime_ns": fixed["ctime"],
                                      "st_atime_ns": st.st_atime_ns})
        return out

    monkeypatch.setattr(pathlib.Path, "stat", stat)


def test_same_tick_rewrite_with_all_stamps_equal_is_seen(home, monkeypatch):
    """Inode, size, mtime and ctime all unchanged by a rewrite (one coarse tick): a stamp that is
    newer than the cache's own read cannot vouch for the content, so it is re-read."""
    import time

    path = home / "config" / "model-slots.json"
    now = time.time_ns()
    _coarse_stat(monkeypatch, path, ino=path.stat().st_ino, mtime=now, ctime=now)
    # Hold the registry's clock at the stamp, so a stalled worker cannot age it past the racy window.
    import hermes_cli.model_registry as registry

    monkeypatch.setattr(registry.time, "time_ns", lambda: now)
    assert slot_resolve("sol")[0] == SOL_ID
    path.write_text(path.read_text(encoding="utf-8").replace(SOL_ID, NEXT_SOL_ID), encoding="utf-8")
    assert slot_resolve("sol")[0] == NEXT_SOL_ID


def test_settled_view_is_served_from_memo(home, monkeypatch):
    """A view whose stamps are older than the racy window is served without a re-read."""
    import pathlib
    import time

    path = home / "config" / "model-slots.json"
    old = time.time_ns() - 60 * 10**9
    _coarse_stat(monkeypatch, path, ino=path.stat().st_ino, mtime=old, ctime=old)
    assert slot_resolve("sol")[0] == SOL_ID
    reads = []
    real_read = pathlib.Path.read_text
    monkeypatch.setattr(pathlib.Path, "read_text",
                        lambda self, *a, **k: reads.append(str(self)) or real_read(self, *a, **k))
    assert slot_resolve("sol")[0] == SOL_ID
    assert str(path) not in reads


# ── the agent: context length, price and wire id run on the resolved id ─────────

def _make_agent(model, provider="cpa"):
    cfg = {"model": {"default": model, "provider": provider}}
    with (
        patch("hermes_cli.config.load_config", return_value=cfg),
        patch("hermes_cli.config.load_config_readonly", return_value=cfg),
        patch("tools.schemas.get_tool_definitions", return_value=[]),
        patch("tools.schemas.check_toolset_requirements", return_value={}),
        patch("agent.process_bootstrap.OpenAI"),
    ):
        return AIAgent(
            model=model, provider=provider, api_key="fake-test-token",
            base_url="http://127.0.0.1:8317/v1", quiet_mode=True,
            skip_context_files=True, skip_memory=True,
        )


def test_slot_seat_gets_the_ids_context_and_price(home):
    from agent.model_metadata import get_model_context_length
    from agent.usage_pricing import get_pricing_entry

    literal = _make_agent(SOL_ID)
    seat = _make_agent("sol")

    assert seat.model == SOL_ID
    assert seat._model_slot == "sol"
    assert literal._model_slot is None
    # P2b (t_2f4dc291): the metadata lookup itself resolves the slot now, for every seat.
    want_ctx = get_model_context_length(SOL_ID, provider="cpa")
    assert get_model_context_length("sol", provider="cpa") == want_ctx
    assert seat.context_compressor.context_length == literal.context_compressor.context_length == want_ctx
    assert get_pricing_entry(seat.model, provider="cpa") is not None
    assert get_pricing_entry(seat.model, provider="cpa") == get_pricing_entry(SOL_ID, provider="cpa")


def test_wire_carries_the_resolved_id(home):
    seat = _make_agent("sol")
    kwargs = seat._build_api_kwargs([{"role": "user", "content": "hi"}])
    assert kwargs["model"] == SOL_ID


def test_flip_moves_the_next_turn_without_reload(home):
    seat = _make_agent("sol")
    from agent.model_slots import refresh_slot_for_turn

    assert refresh_slot_for_turn(seat) is False  # unchanged view: no switch
    _write_view(home, {"sol": NEXT_SOL_ID})
    assert refresh_slot_for_turn(seat) is True
    assert seat.model == NEXT_SOL_ID
    assert seat._model_slot == "sol"
    assert seat._primary_runtime["model"] == NEXT_SOL_ID
    assert seat._build_api_kwargs([{"role": "user", "content": "hi"}])["model"] == NEXT_SOL_ID


def test_flip_waits_while_on_fallback(home):
    seat = _make_agent("sol")
    from agent.model_slots import refresh_slot_for_turn

    _write_view(home, {"sol": NEXT_SOL_ID})
    seat._fallback_activated = True
    assert refresh_slot_for_turn(seat) is False
    assert seat.model == SOL_ID


def test_view_gone_mid_session_keeps_the_id_in_use(home):
    seat = _make_agent("sol")
    from agent.model_slots import refresh_slot_for_turn

    (home / "config" / "model-slots.json").unlink()
    assert refresh_slot_for_turn(seat) is False
    assert seat.model == SOL_ID  # never a bare slot name on the wire


def test_missing_view_agent_passes_through(home):
    (home / "config" / "model-slots.json").unlink()
    seat = _make_agent("sol")
    assert seat.model == "sol"
    assert seat._model_slot is None


def test_literal_seat_untouched_by_refresh(home):
    agent = _make_agent(SOL_ID)
    from agent.model_slots import refresh_slot_for_turn

    _write_view(home, {"sol": NEXT_SOL_ID})
    assert refresh_slot_for_turn(agent) is False
    assert agent.model == SOL_ID


def test_switch_model_to_slot_keeps_slot(home):
    agent = _make_agent("claude-opus-5-5", provider="cpa")
    agent.switch_model("sol", "cpa", api_key="fake-test-token", base_url="http://127.0.0.1:8317/v1")
    assert agent.model == SOL_ID
    assert agent._model_slot == "sol"
    agent.switch_model(SOL_ID, "cpa", api_key="fake-test-token", base_url="http://127.0.0.1:8317/v1")
    assert agent._model_slot is None


# ── status line ───────────────────────────────────────────────────────────────

def _status_snapshot(agent_ns):
    from datetime import datetime
    from cli import HermesCLI

    cli_obj = HermesCLI.__new__(HermesCLI)
    cli_obj.model = "sol"
    cli_obj.session_start = datetime.now()
    cli_obj.conversation_history = []
    cli_obj.agent = agent_ns
    return cli_obj._get_status_bar_snapshot()


def _status_agent(**kw):
    from types import SimpleNamespace

    base = dict(
        model=SOL_ID, provider="cpa", base_url="", session_input_tokens=0, session_output_tokens=0,
        session_cache_read_tokens=0, session_cache_write_tokens=0, session_prompt_tokens=0,
        session_completion_tokens=0, session_total_tokens=0, session_api_calls=0,
        get_rate_limit_state=lambda: None,
        context_compressor=SimpleNamespace(last_prompt_tokens=0, context_length=1_050_000, compression_count=0),
    )
    base.update(kw)
    return SimpleNamespace(**base)


def test_status_line_shows_slot_and_id():
    assert _status_snapshot(_status_agent(_model_slot="sol"))["model_short"] == f"sol -> {SOL_ID}"


def test_status_line_literal_and_fallback_show_the_id_only():
    assert _status_snapshot(_status_agent())["model_short"] == SOL_ID
    snap = _status_snapshot(_status_agent(model="claude-opus-5-5", _model_slot="sol", _fallback_activated=True))
    assert snap["model_short"] == "claude-opus-5-5"


# ── Prism round 1 (#466): prefix, gateway eviction, configured context ceiling ──

def test_prefixed_slot_seat_keeps_its_lane_across_turns(home):
    """``cpa/sol``: the slot kept on the agent carries the lane, so the turn-start refresh neither
    re-switches on an unchanged view nor drops the prefix on a flip."""
    from agent.model_slots import refresh_slot_for_turn
    from hermes_cli.model_registry import _split_prefixed

    seat = _make_agent("cpa/sol")
    assert seat._model_slot == "cpa/sol"
    assert _split_prefixed(seat.model)[1] == SOL_ID
    assert refresh_slot_for_turn(seat) is False  # unchanged view: no switch every turn
    _write_view(home, {"sol": NEXT_SOL_ID})
    assert refresh_slot_for_turn(seat) is True
    assert _split_prefixed(seat.model)[1] == NEXT_SOL_ID
    assert seat._model_slot == "cpa/sol"


def _evict_probe(cfg_model, agent, override=None):
    from types import SimpleNamespace
    from gateway.run_turn import GatewayTurnMixin

    evicted = []
    runner = SimpleNamespace(
        _evict_cached_agent=evicted.append,
        _session_model_override=lambda _k: override,
    )
    from gateway.run_agent_cache import GatewayAgentCacheMixin as _Cache
    runner._fallback_baseline_model = lambda k, s, a, **kw: _Cache._fallback_baseline_model(runner, k, s, a, **kw)
    runner._is_intentional_model_switch = lambda k, a, c: _Cache._is_intentional_model_switch(runner, k, a, c)
    turn_ctx = SimpleNamespace(session_key="s1", source=None, agent_holder=[agent], result_holder=[{"failed": False}])
    with patch("gateway.run._resolve_gateway_model", return_value=cfg_model):
        GatewayTurnMixin._run_agent_evict_on_fallback(runner, turn_ctx)
    return evicted


def test_gateway_keeps_a_slot_seats_cached_agent(home):
    from types import SimpleNamespace

    agent = SimpleNamespace(model=SOL_ID, provider="cpa", _model_slot="sol")
    assert _evict_probe("sol", agent) == []
    # /model sol stores the slot as the session override: still intentional.
    assert _evict_probe("claude-opus-5-5", agent, override={"model": "sol"}) == []
    # Real drift still evicts.
    drift = SimpleNamespace(model="claude-opus-5-5", provider="cpa", _model_slot=None)
    assert _evict_probe("sol", drift) == ["s1"]


def test_configured_context_ceiling_kept_for_a_slot_default(home):
    cfg = {"model": {"default": "sol", "provider": "cpa", "context_length": 400_000}}
    with (
        patch("hermes_cli.config.load_config", return_value=cfg),
        patch("hermes_cli.config.load_config_readonly", return_value=cfg),
        patch("tools.schemas.get_tool_definitions", return_value=[]),
        patch("tools.schemas.check_toolset_requirements", return_value={}),
        patch("agent.process_bootstrap.OpenAI"),
    ):
        seat = AIAgent(
            model="sol", provider="cpa", api_key="fake-test-token",
            base_url="http://127.0.0.1:8317/v1", quiet_mode=True,
            skip_context_files=True, skip_memory=True,
        )
    assert seat.model == SOL_ID
    assert seat._config_context_length == 400_000
    assert seat.context_compressor.context_length == 400_000


# ── the chat is told once when its slot moves ───────────────────────────────

def _turn(agent, text):
    """One real turn against a stubbed provider; the slot lines its status rail got."""
    from types import SimpleNamespace

    lines = []
    agent.status_callback = lambda _event, message: lines.append(message)

    def call(api_kwargs, **_kw):
        message = SimpleNamespace(content="done", tool_calls=None)
        return SimpleNamespace(choices=[SimpleNamespace(message=message, finish_reason="stop")],
                               model=api_kwargs["model"], usage=None)

    with (
        patch.object(agent, "_interruptible_api_call", side_effect=call),
        patch.object(agent, "_interruptible_streaming_api_call", side_effect=call),
        patch("run_agent.OpenAI"), patch("agent.process_bootstrap.OpenAI"),
    ):
        assert agent.run_conversation(text)["final_response"] == "done"
    return [line for line in lines if "Model update" in line]


@pytest.mark.usefixtures("no_endpoint_probes")
@pytest.mark.parametrize("rebuilt", [False, True])
def test_a_slot_move_posts_once(home, rebuilt):
    """``rebuilt``: the agent was evicted between the turns, so only the session's saved baseline knows
    the earlier model."""
    from agent.notice_text import NoticeKind, notice_kind
    from agent.route_identity import seed_known

    saved = []
    agent = _make_agent("sol")
    seed_known(agent, None, saved.append)
    assert _turn(agent, "first") == []

    _write_view(home, {"sol": NEXT_SOL_ID})
    if rebuilt:
        agent = _make_agent("sol")
        seed_known(agent, json.loads(json.dumps(saved[-1])), saved.append)
    (line,) = _turn(agent, "second")
    assert SOL_ID in line and NEXT_SOL_ID in line and '"sol"' in line
    assert notice_kind(line) is NoticeKind.ROUTE_CHANGE
    assert _turn(agent, "third") == []


@pytest.mark.usefixtures("no_endpoint_probes")
def test_a_model_the_user_picked_is_not_a_slot_move(home):
    agent = _make_agent("sol")
    assert _turn(agent, "first") == []
    agent.switch_model("opus", "cpa", api_key="fake-test-token", base_url="http://127.0.0.1:8317/v1")
    assert _turn(agent, "second") == []
