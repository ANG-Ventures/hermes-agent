"""Defaults the fork keeps where upstream changed its own (parity 2026-12-22, rulings R3-2 and R6).

Each value is read with the key UNSET, through the code that consumes it where that is cheap, so a later
sync that takes upstream's default (in DEFAULT_CONFIG or in a reader's own fallback) goes red here.
"""

import pytest

from hermes_cli.config import DEFAULT_CONFIG, load_config


@pytest.fixture
def unset_config(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    (tmp_path / "config.yaml").write_text("{}\n", encoding="utf-8")
    return load_config()


@pytest.mark.parametrize("path, kept", [
    ("agent.clarify_timeout", 3600),
    ("agent.offline_wait_minutes", 0),
    ("compression.codex_responses_native", False),
    ("compression.prepare_ahead", False),
    ("delegation.max_iterations", 250),
    ("goals.max_turns", 20),
    ("lsp.enabled", True),
    ("lsp.install_strategy", "auto"),
    ("plugins.auto_apply", False),
    ("fallback.no_first_byte_budget_seconds", 600),
    ("fallback.still_waiting_notice_seconds", 120),
    ("runtime.malloc_arena_max", 0),
    ("voice.voice_chat_mode", "chained"),
    ("auxiliary.voice_chat.reasoning_effort", ""),
    ("tts.openai.voice", "alloy"),
    ("model_catalog.url", "https://hermes-agent.nousresearch.com/docs/api/model-catalog.json"),
])
def test_unset_key_reads_the_fork_value(unset_config, path, kept):
    value = unset_config
    for part in path.split("."):
        value = value[part]
    assert value == kept and type(value) is type(kept)


def test_reader_fallbacks_match_the_shipped_defaults():
    from approval.clarify_gateway import resolve_clarify_timeout
    from session_rules.automation import DEFAULT_MAX_TURNS
    from hermes_cli.plugins_cadence import auto_apply_enabled

    assert resolve_clarify_timeout({}) == DEFAULT_CONFIG["agent"]["clarify_timeout"] == 3600
    assert DEFAULT_MAX_TURNS == DEFAULT_CONFIG["goals"]["max_turns"] == 20
    assert auto_apply_enabled(lambda _section, _key: None) is False
