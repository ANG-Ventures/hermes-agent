"""Chat ``/model X --reasoning <level>`` applies the effort on the LIVE handler (t_d61d063b).

The flag was parsed but only the shadowed mixin copy read it, so the live handler in
gateway/slash_commands.py switched the model and dropped the effort. Real adapter session task,
real fork /model handler, real SessionStore; switch_model is stubbed (no network).
"""

import hermes_yaml as yaml
import pytest

from tests.gateway.test_model_switch_reply_first import _Harness, _drained, _ev, _source, _switched
from tests.gateway.test_turn_lease_flush_window import _wait_for

SET_SESSION = "Reasoning effort set to `high` (session only"


def _effort(h, model="gpt-5.5"):
    rc = h.runner._resolve_session_reasoning_config(source=_source(), session_key=h.key(), model=model)
    return (rc or {}).get("effort")


async def _run(h, text, needle):
    await h.adapter.handle_message(_ev(text))
    await _wait_for(lambda: h.sent_with(needle), f"reply to {text!r}")
    await _drained(h)


def _harness(tmp_path, monkeypatch):
    h = _Harness(tmp_path, monkeypatch)
    h.db.release.set()
    return h


@pytest.mark.asyncio
async def test_typed_reasoning_flag_applies_high_and_says_so(tmp_path, monkeypatch):
    h = _harness(tmp_path, monkeypatch)
    await _run(h, "/model gpt-5.5 --reasoning high", _switched("gpt-5.5"))
    assert h.runner._session_model_overrides[h.key()]["model"] == "gpt-5.5"
    assert _effort(h) == "high"
    reply = h.sent_with(_switched("gpt-5.5"))[0]
    assert "Reasoning: high" in reply
    assert SET_SESSION in reply


@pytest.mark.asyncio
async def test_model_only_switch_leaves_effort_untouched(tmp_path, monkeypatch):
    h = _harness(tmp_path, monkeypatch)
    h.runner._set_session_reasoning_override(h.key(), {"enabled": True, "effort": "low"})
    await _run(h, "/model gpt-5.5", _switched("gpt-5.5"))
    assert _effort(h) == "low"
    assert not h.sent_with("Reasoning effort set to")


@pytest.mark.asyncio
async def test_invalid_level_is_refused_and_nothing_switches(tmp_path, monkeypatch):
    h = _harness(tmp_path, monkeypatch)
    await _run(h, "/model gpt-5.5 --reasoning loud", "/model --reasoning takes")
    assert h.key() not in h.runner._session_model_overrides
    assert _effort(h) is None


@pytest.mark.asyncio
async def test_once_pick_does_not_carry_the_effort(tmp_path, monkeypatch):
    h = _harness(tmp_path, monkeypatch)
    await _run(h, "/model gpt-5.5 --once --reasoning high", _switched("gpt-5.5"))
    assert _effort(h) is None
    assert not h.sent_with("Reasoning effort set to")


@pytest.mark.asyncio
async def test_global_pick_saves_the_effort_to_config(tmp_path, monkeypatch):
    h = _harness(tmp_path, monkeypatch)
    await _run(h, "/model gpt-5.5 --global --reasoning high", _switched("gpt-5.5"))
    cfg = yaml.safe_load(h.cfg_path.read_text())
    assert cfg["agent"]["reasoning_effort"] == "high"
    assert h.sent_with("Reasoning effort set to `high` (saved to config)")


@pytest.mark.asyncio
async def test_agent_queued_switch_applies_the_effort(tmp_path, monkeypatch):
    h = _harness(tmp_path, monkeypatch)
    runner, queued = h.runner, {}

    async def handler(event):
        if event.get_command() in ("model", "m"):
            return await runner._handle_model_command(event)
        await runner.async_session_store.get_or_create_session(event.source)
        queued["refusal"] = runner._queue_agent_route_request(
            h.key(), ["/model gpt-5.5 --reasoning high --session"])
        return "turn reply"

    h.adapter.set_message_handler(handler)
    await _run(h, "switch to gpt-5.5, high effort", _switched("gpt-5.5"))
    assert queued["refusal"] is None
    assert _effort(h) == "high"
    assert h.sent_with(SET_SESSION)


def _gate(h, user_allowed):
    """Telegram DMs gated: admin is user 1, everyone else may run only ``user_allowed``."""
    from gateway.config import GatewayConfig, Platform, PlatformConfig
    h.runner.config = GatewayConfig(platforms={Platform.TELEGRAM: PlatformConfig(
        enabled=True, extra={"allow_admin_from": ["1"], "user_allowed_commands": user_allowed})})


@pytest.mark.asyncio
async def test_effort_flag_needs_reasoning_access_and_nothing_changes(tmp_path, monkeypatch):
    # Prism e5e726459fb5: allowed /model but not /reasoning must not set effort via the flag.
    h = _harness(tmp_path, monkeypatch)
    _gate(h, ["model"])
    await _run(h, "/model gpt-5.5 --global --reasoning high", "/reasoning")
    assert h.key() not in h.runner._session_model_overrides
    assert "reasoning_effort" not in (yaml.safe_load(h.cfg_path.read_text()).get("agent") or {})
    assert not h.sent_with(_switched("gpt-5.5"))
    # The same user's model-only pick still goes through.
    await _run(h, "/model gpt-5.5", _switched("gpt-5.5"))
    assert _effort(h) is None


@pytest.mark.asyncio
async def test_effort_flag_applies_when_reasoning_is_allowed(tmp_path, monkeypatch):
    h = _harness(tmp_path, monkeypatch)
    _gate(h, ["model", "reasoning"])
    await _run(h, "/model gpt-5.5 --reasoning high", _switched("gpt-5.5"))
    assert _effort(h) == "high"


@pytest.mark.asyncio
async def test_session_pick_refused_without_reasoning_access(tmp_path, monkeypatch):
    h = _harness(tmp_path, monkeypatch)
    h.runner._set_session_reasoning_override(h.key(), {"enabled": True, "effort": "low"})
    _gate(h, ["model"])
    await _run(h, "/model gpt-5.5 --reasoning high", "/reasoning")
    assert h.key() not in h.runner._session_model_overrides
    assert _effort(h) == "low"


@pytest.mark.asyncio
async def test_admin_gets_both_changes(tmp_path, monkeypatch):
    from gateway.session_identity import replace_source
    h = _harness(tmp_path, monkeypatch)
    _gate(h, [])
    ev = _ev("/model gpt-5.5 --reasoning high")
    ev.source = replace_source(ev.source, user_id="1")
    await h.adapter.handle_message(ev)
    await _wait_for(lambda: h.sent_with(_switched("gpt-5.5")), "admin reply")
    await _drained(h)
    assert h.runner._session_model_overrides[h.key()]["model"] == "gpt-5.5"
    assert _effort(h) == "high"


@pytest.mark.asyncio
async def test_agent_queued_pick_refused_without_reasoning_access(tmp_path, monkeypatch):
    h = _harness(tmp_path, monkeypatch)
    _gate(h, ["model"])
    runner, queued = h.runner, {}

    async def handler(event):
        if event.get_command() in ("model", "m"):
            return await runner._handle_model_command(event)
        await runner.async_session_store.get_or_create_session(event.source)
        queued["refusal"] = runner._queue_agent_route_request(
            h.key(), ["/model gpt-5.5 --reasoning high --session"], user_id="2")
        return "turn reply"

    h.adapter.set_message_handler(handler)
    await _run(h, "switch to gpt-5.5, high effort", "turn reply")
    assert queued["refusal"] and "/reasoning" in queued["refusal"]
    assert h.key() not in h.runner._session_model_overrides
    assert _effort(h) is None
