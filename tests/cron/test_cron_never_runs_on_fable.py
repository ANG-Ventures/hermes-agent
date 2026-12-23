"""A cron run never ends on a flagship model (owner rulings 2026-12-22: Fable t_b91d9547, Mythos and Astra
t_3aba59ec). Drives the real ``run_job``;
the stub agent walks the chain it was given, as the conversation loop does on a 503."""

from unittest.mock import MagicMock, patch

import pytest

from cron.scheduler import run_job

# Agent jobs run inside the gateway owner since parity slice 2; the fixture replaces only the client transport.
pytestmark = pytest.mark.usefixtures("cron_owner")

# The live main config on 2026-12-21: a Fable primary whose own lanes come first.
_CONFIG = """\
model: {default: claude-fable-5-2, provider: claude-alr}
fallback_providers:
  - {provider: claude-dtlr, model: claude-fable-5-2}
  - {provider: claude-btpr, model: claude-fable-5-2}
  - {provider: claude-alr, model: claude-opus-5-5}
  - {provider: claude-dtlr, model: claude-opus-5-5}
"""
_FABLE_ONLY = """\
model: {default: claude-fable-5-2, provider: claude-alr}
fallback_providers:
  - {provider: claude-dtlr, model: claude-fable-5-2}
"""


def _run(tmp_path, job, *, overloaded=(), config=_CONFIG, agent_kwargs=None):
    (tmp_path / "config.yaml").write_text(config, encoding="utf-8")
    served, alerts = [], []

    def make_agent(**kw):
        agent = MagicMock(_last_fallback_event=None)
        if agent_kwargs is not None:
            agent_kwargs.update(kw)

        def converse(*_a, **_k):
            steps = [(kw["provider"], kw["model"])]
            steps += [(e["provider"], e["model"]) for e in kw["fallback_model"] or []]
            for step in steps:
                if step[1] not in overloaded:
                    served.append(step)
                    return {"final_response": "ok"}
            return {"failed": True, "error": "HTTP 503: no eligible sub"}

        agent.run_conversation.side_effect = converse
        return agent

    def resolve(**kw):
        return {"api_key": "k", "base_url": "https://example.invalid/v1", "api_mode": "chat_completions",
                "provider": kw.get("requested") or "claude-alr"}

    with patch("cron.scheduler._hermes_home", tmp_path), \
         patch("cron.scheduler._get_hermes_home", return_value=tmp_path), \
         patch("cron.scheduler_delivery._resolve_origin", return_value=None), \
         patch("hermes_cli.env_loader.load_hermes_dotenv"), \
         patch("hermes_cli.env_loader.reset_secret_source_cache"), \
         patch("hermes_cli.runtime_provider.resolve_runtime_provider", side_effect=resolve), \
         patch("tools.mcp_tool_discovery.discover_mcp_tools", return_value=[]), \
         patch("cron.scheduler._deliver_result", side_effect=lambda j, m, **k: alerts.append(m)), \
         patch("run_agent.AIAgent", side_effect=make_agent):
        success, _output, _final, error = run_job({"id": "b972c9e3ed5d", "name": "failsafe", "prompt": "hi", **job})
    return success, error or "", served, alerts


def test_incident_2026_12_21_overloaded_opus_does_not_end_on_fable(tmp_path):
    success, error, served, _ = _run(
        tmp_path, {"provider": "claude-dtlr", "model": "claude-opus-5-5"}, overloaded={"claude-opus-5-5"})
    assert served == []
    assert success is False
    assert "503" in error and "cron_flagship_refused: claude-dtlr/claude-fable-5-2" in error


def test_incident_2026_12_15_row_without_model_or_provider_does_not_take_the_fable_main_model(tmp_path):
    success, _error, served, alerts = _run(tmp_path, {"name": "mstr-dayplus-cron-tcc-test"})
    assert (success, served) == (True, [("claude-alr", "claude-opus-5-5")])
    assert len(alerts) == 1 and "crons never run on a flagship model" in alerts[0]


def test_row_that_names_fable_falls_to_the_next_other_step(tmp_path):
    success, _error, served, alerts = _run(tmp_path, {"provider": "claude-alr", "model": "claude-fable-5-2"})
    assert (success, served) == (True, [("claude-alr", "claude-opus-5-5")])
    assert len(alerts) == 1 and "crons never run on a flagship model" in alerts[0]


@pytest.mark.parametrize("key", ["api_mode", "transport"])
def test_promoted_step_keeps_its_configured_transport(tmp_path, key):
    built = {}
    _run(tmp_path, {}, agent_kwargs=built, config=f"""model: {{default: claude-fable-5-2, provider: claude-alr}}
fallback_providers:
  - {{provider: custom, model: claude-opus-5-5, base_url: 'https://relay.example.test/v1', {key}: anthropic_messages}}
""")
    assert (built["model"], built["api_mode"]) == ("claude-opus-5-5", "anthropic_messages")


def test_declared_fable_step_is_skipped(tmp_path):
    _s, _e, served, _ = _run(tmp_path, {
        "provider": "claude-dtlr", "model": "claude-opus-5-5", "allow_cross_provider_fallback": True,
        "fallback": [{"provider": "claude-dtlr", "model": "claude-fable-5-2"}, {"provider": "cpa", "model": "gpt-6.2-sol"}],
    }, overloaded={"claude-opus-5-5"})
    assert served == [("cpa", "gpt-6.2-sol")]


def test_fable_with_no_other_step_fails_by_name(tmp_path):
    success, error, served, _ = _run(tmp_path, {}, config=_FABLE_ONLY)
    assert (success, served) == (False, [])
    assert "CronFlagshipRefused" in error and "crons never run on a flagship model" in error


def test_a_route_without_fable_is_untouched():
    from cron.fork_ext.fable_refusal import admit
    chain = [{"provider": "cpa", "model": "gpt-6.2-sol"}]
    route = admit("j", "claude-opus-5-5", chain)
    assert route.chain is chain and route.failure_note() == ""


_FLAGSHIPS = [("claude-dtlr", "claude-mythos-5-2"), ("claude-dtlr", "mythos"), ("cpa", "gpt-6.3-astra"),
              ("cpa", "astra"), ("claude-dtlr", "claude-fable-5-2")]


@pytest.mark.parametrize("provider,model", _FLAGSHIPS)
def test_every_flagship_is_refused_as_primary_and_struck_as_fallback(tmp_path, provider, model):
    flagship, sol = {"provider": provider, "model": model}, {"provider": "openai-codex", "model": "gpt-6.2-sol"}
    # Primary: the run moves to the next step and says so.
    success, _error, served, alerts = _run(tmp_path, {
        **flagship, "allow_cross_provider_fallback": True, "fallback": [sol]})
    assert (success, served) == (True, [("openai-codex", "gpt-6.2-sol")])
    assert len(alerts) == 1 and "crons never run on a flagship model" in alerts[0]
    # Primary with no other step: refused by name.
    config = f"model: {{default: {model}, provider: {provider}}}\n"
    success, error, served, _ = _run(tmp_path, {}, config=config)
    assert (success, served) == (False, []) and "CronFlagshipRefused" in error
    # Fallback step: struck, the rest of the chain kept.
    _s, _e, served, _ = _run(tmp_path, {
        "provider": "claude-dtlr", "model": "claude-opus-5-5", "allow_cross_provider_fallback": True,
        "fallback": [flagship, sol]}, overloaded={"claude-opus-5-5"})
    assert served == [("openai-codex", "gpt-6.2-sol")]


def test_the_family_list_is_the_shared_one_and_kanban_config_cannot_narrow_it(tmp_path, monkeypatch):
    from hermes_cli import model_policy
    config = _FABLE_ONLY + "kanban: {banned_worker_model_substrings: [ultra-worker]}\n"
    success, _error, served, _ = _run(tmp_path, {}, config=config)
    assert (success, served) == (False, [])
    monkeypatch.setattr(model_policy, "FLAGSHIP_MODEL_SUBSTRINGS", ("nextflag",))
    success, _error, served, _ = _run(tmp_path, {}, config="model: {default: nextflag-1, provider: cpa}\n")
    assert (success, served) == (False, [])
