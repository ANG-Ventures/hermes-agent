"""A cron job whose primary provider failed credential resolution and ran on a fallback entry must say
so in the delivered report (#74349): the cron agent has no status rail, so the pre-agent switch would
otherwise live only in the scheduler log. Drives the real ``run_job`` path with AIAgent and
``resolve_runtime_provider`` mocked."""
from unittest.mock import MagicMock, patch

from hermes_cli.auth import AuthError
from tests.cron.test_scheduler import _run_owned_job, close_storage_handles

_JOB = {"id": "fb-test", "name": "fb test", "prompt": "hello", "model": None, "provider": None,
        "provider_snapshot": None, "base_url": None}


def _run(tmp_path, *, response: str, primary_fails: bool, event=None):
    (tmp_path / "config.yaml").write_text(
        "model:\n  default: gpt-5.6-sol\n  provider: openai-codex\n"
        "fallback_providers:\n  - provider: anthropic\n    model: claude-sonnet-5\n    api_key: fb-key\n")

    fake_db = MagicMock()

    def _resolve(**kwargs):
        # An unpinned job resolves the primary with requested=None (persisted config); only the
        # fallback entry names its provider explicitly.
        if primary_fails and kwargs.get("requested") != "anthropic":
            raise AuthError("token expired", code="refresh_failed", relogin_required=True)
        return {"api_key": "k", "base_url": "https://example.invalid/v1",
                "provider": kwargs.get("requested") or "openai-codex", "api_mode": "chat_completions"}

    with patch("cron.scheduler._hermes_home", tmp_path), \
         patch("cron.scheduler._get_hermes_home", return_value=tmp_path), \
         patch("cron.scheduler_delivery._resolve_origin", return_value=None), \
         patch("hermes_cli.env_loader.load_hermes_dotenv"), \
         patch("hermes_cli.env_loader.reset_secret_source_cache"), \
         patch("persistence_assembly.open_persistence", return_value=fake_db), \
         patch("hermes_cli.runtime_provider.resolve_runtime_provider", side_effect=_resolve), \
         patch("run_agent.AIAgent") as agent_cls:
        agent_cls.return_value.run_conversation.return_value = {"final_response": response}
        if event:
            agent_cls.return_value._last_fallback_event = event
            agent_cls.return_value.provider, agent_cls.return_value.model = event["new_provider"], event["new_model"]
        # Cron turns execute inside the gateway owner: drive the production owner bridge.
        success, _output, final, error = _run_owned_job(dict(_JOB), tmp_path, fake_db)
    return success, final, error, agent_cls.call_args.kwargs


def test_fallback_run_prepends_the_switch_notice_to_the_delivered_report(tmp_path):
    success, final, error, agent_kwargs = _run(tmp_path, response="Morning brief: all green.", primary_fails=True)
    assert (success, error) == (True, None)
    assert agent_kwargs["provider"] == "anthropic" and agent_kwargs["model"] == "claude-sonnet-5"
    assert "_fallback_notice" not in agent_kwargs
    first, _, rest = final.partition("\n\n")
    assert "openai-codex/gpt-5.6-sol unavailable (its login expired or was revoked)" in first
    assert "anthropic/claude-sonnet-5" in first
    assert rest == "Morning brief: all green."


def test_primary_run_and_silent_fallback_run_are_untouched(tmp_path):
    _s, final, _e, _k = _run(tmp_path, response="Morning brief: all green.", primary_fails=False)
    assert final == "Morning brief: all green."
    # [SILENT] keeps its whole-response contract so the delivery stays suppressed.
    _s, final, _e, _k = _run(tmp_path, response="[SILENT]", primary_fails=True)
    assert final == "[SILENT]"


def test_switch_before_and_during_the_run_is_one_line_naming_the_jobs_own_route(tmp_path):
    event = {"old_provider": "anthropic", "old_model": "claude-sonnet-5", "new_provider": "xai", "new_model": "grok-4.7",
             "reason_label": "rate limit"}
    with patch("cron.scheduler._deliver_result", return_value=None) as deliver:
        _s, final, _e, _k = _run(tmp_path, response="Brief.", primary_fails=True, event=event)
        assert final == ("⚠️ xai/grok-4.7 answered instead of openai-codex/gpt-5.6-sol. Reason: login failed."
                         "\n\nBrief.")
        assert "`openai-codex/gpt-5.6-sol` → `xai/grok-4.7` (reason: **login failed**)" in deliver.call_args.args[1]
        _s, final, _e, _k = _run(tmp_path, response="[SILENT]", primary_fails=False, event=event)
        assert final == "[SILENT]"
