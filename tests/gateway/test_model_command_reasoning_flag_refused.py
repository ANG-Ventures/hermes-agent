"""Chat ``/model X --reasoning <level>`` is refused before anything changes (t_d61d063b).

On chat surfaces the effort never rides with a model switch: the model, the effort, config.yaml
and the session row stay as they were, and the reply says to send ``/reasoning`` on its own.
Real adapter session task, real /model handler, real SessionStore; switch_model is stubbed.
"""

import pytest

from tests.gateway.test_model_switch_reply_first import _Harness, _drained, _ev, _source, _switched
from tests.gateway.test_turn_lease_flush_window import _wait_for

REFUSED = "The model was not switched"


def _effort(h, model="gpt-5.5"):
    rc = h.runner._resolve_session_reasoning_config(source=_source(), session_key=h.key(), model=model)
    return (rc or {}).get("effort")


def _harness(tmp_path, monkeypatch):
    h = _Harness(tmp_path, monkeypatch)
    h.db.release.set()
    h.runner._set_session_reasoning_override(h.key(), {"enabled": True, "effort": "low"})
    return h


async def _run(h, text, needle):
    await h.adapter.handle_message(_ev(text))
    await _wait_for(lambda: h.sent_with(needle), f"reply to {text!r}")
    await _drained(h)


def _assert_nothing_changed(h, cfg_before):
    assert h.key() not in h.runner._session_model_overrides
    assert _effort(h) == "low"
    assert h.cfg_path.read_bytes() == cfg_before
    assert h.runner.session_store.get_model_override(h.key()) is None
    assert h.db.models == []
    assert not h.sent_with(_switched("gpt-5.5"))


@pytest.mark.asyncio
@pytest.mark.parametrize("flags", ["", "--session", "--global", "--once"])
async def test_typed_pick_with_effort_is_refused_and_nothing_changes(tmp_path, monkeypatch, flags):
    h = _harness(tmp_path, monkeypatch)
    cfg_before = h.cfg_path.read_bytes()
    await _run(h, f"/model gpt-5.5 {flags} --reasoning high".replace("  ", " "), REFUSED)
    reply = h.sent_with(REFUSED)[0]
    assert "`/reasoning high`" in reply and "two commands" in reply
    _assert_nothing_changed(h, cfg_before)


@pytest.mark.asyncio
async def test_agent_queued_pick_with_effort_is_refused_and_nothing_changes(tmp_path, monkeypatch):
    h = _harness(tmp_path, monkeypatch)
    cfg_before = h.cfg_path.read_bytes()
    runner, queued = h.runner, {}

    async def handler(event):
        if event.get_command() in ("model", "m"):
            return await runner._handle_model_command(event)
        await runner.async_session_store.get_or_create_session(event.source)
        queued["refusal"] = runner._queue_agent_route_request(
            h.key(), ["/model gpt-5.5 --reasoning high --session"])
        return "turn reply"

    h.adapter.set_message_handler(handler)
    await _run(h, "switch to gpt-5.5, high effort", REFUSED)
    assert queued["refusal"] is None
    _assert_nothing_changed(h, cfg_before)


@pytest.mark.asyncio
async def test_flagless_pick_still_switches_and_keeps_effort(tmp_path, monkeypatch):
    h = _harness(tmp_path, monkeypatch)
    await _run(h, "/model gpt-5.5", _switched("gpt-5.5"))
    assert h.runner._session_model_overrides[h.key()]["model"] == "gpt-5.5"
    assert _effort(h) == "low"
    assert not h.sent_with(REFUSED)


@pytest.mark.asyncio
async def test_invalid_level_keeps_the_existing_error(tmp_path, monkeypatch):
    h = _harness(tmp_path, monkeypatch)
    await _run(h, "/model gpt-5.5 --reasoning loud", "/model --reasoning takes")
    assert not h.sent_with(REFUSED)
    assert h.key() not in h.runner._session_model_overrides


def test_gateway_help_does_not_advertise_reasoning_on_model():
    from hermes_cli.commands import gateway_help_lines, resolve_command
    from hermes_cli.commands_platforms import slack_native_slashes

    line = next(x for x in gateway_help_lines() if x.startswith("`/model"))
    assert "--reasoning" not in line and "--global" in line
    assert all("--reasoning" not in hint for name, _d, hint in slack_native_slashes() if name in ("model", "m"))
    assert "--reasoning" in resolve_command("model").args_hint  # the terminal app still offers it
