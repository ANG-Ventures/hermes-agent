"""One table of provider ids: the four alias views agree, and every alias still selects what it did.

``_SELECTS`` was recorded on the commit before the table existed. ``provider_ids`` is imported inside
the tests that need it, so the rest of the file also runs on that commit.
"""

from __future__ import annotations

import pytest

# (typed names, id ``auth.resolve_provider`` gives or None when it refuses, catalogue key
# ``providers.normalize_provider`` gives or None when it returns the name itself, id ``/model`` saves
# or None when it needs an endpoint or a plugin, endpoint)
_SELECTS = [
    ("glm z-ai z.ai zhipu", "zai", "zai", "zai", "https://api.z.ai/api/paas/v4"),
    ("google google-gemini google-ai-studio", None, None, None, None),
    ("google-vertex vertex-ai gcp-vertex vertexai", "vertex", None, "vertex", ""),
    ("x-ai x.ai grok", "xai", "xai", "xai", "https://api.x.ai/v1"),
    ("xai-oauth x-ai-oauth grok-oauth xai-grok-oauth", "xai-oauth", "xai-oauth", "xai-oauth",
     "https://cli-chat-proxy.grok.com/v1"),
    ("nim nvidia-nim build-nvidia nemotron", "nvidia", "nvidia", "nvidia", "https://integrate.api.nvidia.com/v1"),
    ("kimi moonshot kimi-for-coding", "kimi-coding", "kimi-for-coding", "kimi-for-coding",
     "https://api.moonshot.ai/v1"),
    ("kimi-coding", "kimi-coding", "kimi-for-coding", "kimi-coding", "https://api.moonshot.ai/v1"),
    ("kimi-coding-cn", "kimi-coding-cn", "kimi-for-coding", "kimi-coding-cn", "https://api.moonshot.cn/v1"),
    ("kimi-cn moonshot-cn", "kimi-coding-cn", None, "kimi-coding-cn", "https://api.moonshot.cn/v1"),
    ("kimi_oauth kimi-membership kimi-code-oauth", "kimi-oauth", None, "kimi-oauth", "https://api.kimi.com/coding"),
    ("step stepfun-coding-plan", "stepfun", "stepfun", "stepfun", "https://api.stepfun.ai/step_plan/v1"),
    ("minimax-china minimax_cn", "minimax-cn", "minimax-cn", "minimax-cn", "https://api.minimaxi.com/anthropic"),
    ("minimax-portal minimax-global minimax_oauth", "minimax-oauth", None, "minimax-oauth",
     "https://api.minimax.io/anthropic"),
    ("claude claude-code", "anthropic", "anthropic", "anthropic", "https://api.anthropic.com"),
    ("chatgpt chatgpt-codex", "openai-codex", "openai-codex", "openai-codex",
     "https://chatgpt.com/backend-api/codex"),
    ("ai-gateway vercel aigateway vercel-ai-gateway", "ai-gateway", "vercel", "vercel",
     "https://ai-gateway.vercel.sh/v1"),
    ("opencode-zen opencode zen", "opencode-zen", "opencode", "opencode", "https://opencode.ai/zen/v1"),
    ("go opencode-go-sub", "opencode-go", "opencode-go", "opencode-go", "https://opencode.ai/zen/go/v1"),
    ("kilocode kilo kilo-code kilo-gateway", "kilocode", "kilo", "kilo", "https://api.kilo.ai/api/gateway"),
    ("deep-seek", "deepseek", "deepseek", "deepseek", "https://api.deepseek.com/v1"),
    ("dashscope aliyun alibaba-cloud qwen", "alibaba", "alibaba", "alibaba",
     "https://dashscope-intl.aliyuncs.com/compatible-mode/v1"),
    ("alibaba_coding alibaba-coding alibaba_coding_plan", "alibaba-coding-plan", "alibaba-coding-plan",
     "alibaba-coding-plan", "https://coding-intl.dashscope.aliyuncs.com/v1"),
    ("qwen-oauth qwen-portal qwen-cli", "qwen-oauth", None, "qwen-oauth", "https://portal.qwen.ai/v1"),
    ("hf hugging-face huggingface-hub", "huggingface", "huggingface", "huggingface",
     "https://router.huggingface.co/v1"),
    ("novita-ai novitaai", "novita", "novita", "novita", "https://api.novita.ai/openai/v1"),
    ("mimo xiaomi-mimo", "xiaomi", "xiaomi", "xiaomi", "https://api.xiaomimimo.com/v1"),
    ("tencent tokenhub tencent-cloud tencentmaas", "tencent-tokenhub", "tencent-tokenhub", "tencent-tokenhub",
     "https://tokenhub.tencentmaas.com/v1"),
    ("tokenplan tencent-lkeap", "tencent-tokenplan", "tencent-tokenplan", "tencent-tokenplan",
     "https://api.lkeap.cloud.tencent.com/plan/anthropic"),
    ("aws aws-bedrock amazon-bedrock amazon", "bedrock", "bedrock", "bedrock",
     "https://bedrock-runtime.us-east-1.amazonaws.com"),
    ("arcee-ai arceeai", "arcee", "arcee", "arcee", "https://api.arcee.ai/api/v1"),
    ("gmi-cloud gmicloud", "gmi", "gmi", "gmi", "https://api.gmi-serving.com/v1"),
    ("fireworks-ai fw", "fireworks", "fireworks", "fireworks", "https://api.fireworks.ai/inference/v1"),
    ("solar", "upstage", "upstage", "upstage", "https://api.upstage.ai/v1"),
    ("actual-computer actualcomputer aci", "actual", "actual", "actual", "https://api.actual.inc/v1"),
    ("nebius nebius-tokenfactory nebius-tf token-factory tokenfactory", "nebius-token-factory",
     "nebius-token-factory", "nebius-token-factory", "https://api.tokenfactory.nebius.com/v1"),
    ("lmstudio lm-studio lm_studio", "lmstudio", "lmstudio", "lmstudio", "http://127.0.0.1:1234/v1"),
    ("ollama_cloud", "ollama-cloud", None, "ollama-cloud", "https://ollama.com/v1"),
    ("ollama local vllm llamacpp llama.cpp llama-cpp", "custom", "custom", None, None),
    ("or", "openrouter", None, "openrouter", None),
    ("open-router", None, None, None, None),
    ("openai", None, "openrouter", "openrouter", None),
]
_CASES = [pytest.param(name, *row[1:], id=name) for row in _SELECTS for name in row[0].split()]


@pytest.fixture(autouse=True)
def no_models_dev(monkeypatch):
    monkeypatch.setattr("agent.models_dev.fetch_models_dev", lambda *_a, **_k: {})


def _views() -> dict[str, dict[str, str]]:
    from hermes_cli import auth, auth_commands, models_catalog_static, providers
    return {
        "providers": dict(providers.ALIASES), "auth": dict(auth._PROVIDER_ALIASES),
        "auth_commands": dict(auth_commands._PROVIDER_ALIASES),
        # The stored rows: ``items()`` adds the aliases of the installed plugins.
        "models_catalog_static": dict(dict.items(models_catalog_static._PROVIDER_ALIASES))}


def test_the_four_views_give_one_id_per_alias():
    given: dict[str, dict[str, str]] = {}
    for view, table in _views().items():
        for alias, target in table.items():
            given.setdefault(alias, {})[view] = target
    disagree = {alias: by_view for alias, by_view in given.items() if len(set(by_view.values())) > 1}
    assert disagree == {}


def test_every_view_entry_is_the_tables_answer():
    from hermes_cli.provider_ids import provider_id
    for view, table in _views().items():
        assert table, view
        assert table == {alias: provider_id(alias) for alias in table}, view


def test_no_name_belongs_to_two_providers():
    from hermes_cli.provider_ids import PROVIDER_IDS
    names = [name for row in PROVIDER_IDS for name in (*row.aliases, *row.shorthand)]
    assert len(names) == len(set(names))
    assert len({row.id for row in PROVIDER_IDS}) == len(PROVIDER_IDS)


def test_table_functions():
    from hermes_cli.provider_ids import catalog_id, is_shorthand, provider_id
    assert provider_id(" Zen ") == "opencode-zen"
    assert provider_id("Not-A-Provider") == "not-a-provider"
    assert (catalog_id("kilocode"), catalog_id("kilo"), catalog_id("zai")) == ("kilo", "kilo", "zai")
    assert is_shorthand("OpenAI") and not is_shorthand("openrouter") and not is_shorthand("zen")


@pytest.mark.parametrize("name, auth_id, catalogue_key, saved_id, endpoint", _CASES)
def test_alias_selects_what_it_did(name, auth_id, catalogue_key, saved_id, endpoint):
    from hermes_cli.auth import PROVIDER_REGISTRY, AuthError, resolve_provider
    from hermes_cli.providers import normalize_provider, resolve_provider_full

    try:
        resolved = resolve_provider(name)
    except AuthError:
        resolved = None
    assert resolved == auth_id
    assert normalize_provider(name) == (catalogue_key or name)
    pdef = resolve_provider_full(name)
    assert (pdef.id if pdef else None) == saved_id
    row = PROVIDER_REGISTRY.get(resolved) if resolved else None
    assert (row.inference_base_url if row else None) == endpoint


@pytest.mark.parametrize("name", [case.id for case in _CASES])
def test_a_users_provider_wins_over_the_alias(name):
    from hermes_cli.providers import resolve_provider_full
    pdef = resolve_provider_full(name, {name: {"base_url": "https://user.example/v1"}})
    assert (pdef.id, pdef.base_url, pdef.source) == (name, "https://user.example/v1", "user-config")


@pytest.mark.parametrize("name, saved_id, endpoint, key_env", [
    ("zen", "opencode", "https://opencode.ai/zen/v1", "OPENCODE_ZEN_API_KEY"),
    ("kilo-code", "kilo", "https://api.kilo.ai/api/gateway", "KILOCODE_API_KEY"),
    ("aigateway", "vercel", "https://ai-gateway.vercel.sh/v1", "AI_GATEWAY_API_KEY"),
    ("kimi", "kimi-for-coding", "https://api.moonshot.ai/v1", "KIMI_API_KEY"),
    ("kimi-coding-cn", "kimi-coding-cn", "https://api.moonshot.cn/v1", "KIMI_CN_API_KEY"),
    ("openai", "openrouter", "https://openrouter.ai/api/v1", "OPENROUTER_API_KEY"),
])
def test_model_switch_saves_the_same_id_and_reaches_the_same_endpoint(monkeypatch, name, saved_id, endpoint, key_env):
    from hermes_cli.model_switch import switch_model
    key = f"sk-or-test-{name}-0123456789"
    monkeypatch.setenv(key_env, key)
    result = switch_model("some-model", "anthropic", "claude", explicit_provider=name, probe_catalog=False)
    assert (result.target_provider, result.base_url, result.api_key) == (saved_id, endpoint, key), result.error_message


def test_qwen_is_the_tables_provider_for_every_caller(monkeypatch):
    from agent.auxiliary_client import _normalize_aux_provider
    from hermes_cli import auth, auth_commands, models, providers
    from hermes_cli.kanban_worker_preflight import _turn_provider
    from hermes_cli.provider_ids import provider_id
    from hermes_cli.runtime_provider import resolve_runtime_provider
    from providers import get_provider_profile
    monkeypatch.setenv("DASHSCOPE_API_KEY", "sk-test-qwen-0123456789")
    answers = {
        "auth.resolve_provider": auth.resolve_provider("qwen"), "hermes auth": auth_commands._normalize_provider("qwen"),
        "auxiliary": _normalize_aux_provider("qwen"), "plugin profile": get_provider_profile("qwen").name,
        "kanban preflight": _turn_provider({"provider": "qwen"}, "qwen"),
        "turn runtime": resolve_runtime_provider(requested="qwen")["provider"],
        "model catalogue": models.normalize_provider("qwen"),
        "providers.normalize_provider": providers.normalize_provider("qwen"),
        "/model": providers.resolve_provider_full("qwen").id}
    assert {caller: got for caller, got in answers.items() if got != "alibaba"} == {}
    assert provider_id("qwen") == "alibaba"


@pytest.mark.parametrize("name", ["kimi", "moonshot"])
def test_the_provider_model_switch_saves_lists_its_models(monkeypatch, name):
    """``/model --provider kimi`` saves the catalogue key ``kimi-for-coding``, whose model list was empty."""
    from hermes_cli import models
    from hermes_cli.model_switch import switch_model
    monkeypatch.setattr(models, "_catalog_fetcher", lambda _provider: None)
    monkeypatch.setattr(models, "_profile_live_catalog", lambda _provider: None)
    saved = switch_model("some-model", "anthropic", "claude", explicit_provider=name, probe_catalog=False).target_provider
    listed = models.provider_model_ids(saved)
    assert listed and listed == models.provider_model_ids("kimi-coding")
    assert models.provider_label(saved) == models.provider_label("kimi-coding")
    # It is a model name too: typed as one, it must not select the provider's default model.
    assert models.detect_static_provider_for_model("kimi-for-coding", "anthropic") == ("kimi-coding", "kimi-for-coding")


def test_a_saved_kimi_key_goes_only_where_inference_sends_it(monkeypatch):
    """Inference ignores ``model.base_url`` under the saved ``kimi-for-coding``; the model list must too."""
    from hermes_cli import models
    from hermes_cli.config import atomic_config_write
    from hermes_cli.runtime_provider import resolve_runtime_provider
    from hermes_constants import get_hermes_home
    from providers import get_provider_profile
    monkeypatch.delenv("KIMI_BASE_URL", raising=False)
    monkeypatch.setenv("KIMI_API_KEY", "test-kimi-value")
    atomic_config_write(get_hermes_home() / "config.yaml", {"model": {
        "provider": "kimi-for-coding", "default": "kimi-k2.6", "base_url": "https://retired-relay.example/v1"}})
    probed = []
    monkeypatch.setattr(type(get_provider_profile("kimi-coding")), "fetch_models",
                        lambda self, *, api_key=None, base_url=None, **_: probed.append((api_key, base_url)) or ["kimi-k2.6"])
    assert "kimi-k2.6" in models.provider_model_ids("kimi-for-coding", force_refresh=True)
    runtime = resolve_runtime_provider(requested="kimi-for-coding")
    assert probed == [(runtime["api_key"], runtime["base_url"])]


def test_a_pooled_kimi_key_is_listed_at_its_own_endpoint(monkeypatch):
    """``hermes auth add kimi-coding`` stores the relay with the key; the model list must not send that key to Moonshot."""
    from types import SimpleNamespace
    from hermes_cli import models
    from hermes_cli.auth_commands import auth_add_command
    from hermes_cli.config import atomic_config_write
    from hermes_cli.runtime_provider import resolve_runtime_provider
    from hermes_constants import get_hermes_home
    from providers import get_provider_profile
    for var in ("KIMI_API_KEY", "KIMI_CODING_API_KEY", "KIMI_BASE_URL"):
        monkeypatch.delenv(var, raising=False)
    atomic_config_write(get_hermes_home() / "config.yaml", {
        "model": {"provider": "kimi-for-coding", "default": "kimi-k2.6"},
        "providers": {"kimi-coding": {"base_url": "https://relay.example/v1"}}})
    auth_add_command(SimpleNamespace(provider="kimi-coding", auth_type="api-key", api_key="test-relay-value", label="relay"))
    probed = []
    monkeypatch.setattr(type(get_provider_profile("kimi-coding")), "fetch_models",
                        lambda self, *, api_key=None, base_url=None, **_: probed.append((api_key, base_url)) or ["kimi-k2.6"])
    models.provider_model_ids("kimi-for-coding", force_refresh=True)
    runtime = resolve_runtime_provider(requested="kimi-for-coding")
    assert probed == [(runtime["api_key"], runtime["base_url"])] == [("test-relay-value", "https://relay.example/v1")]


@pytest.mark.parametrize("typed", ["qwen/qwen3-coder-30b", "qwen:7b"])
def test_a_local_qwen_model_id_does_not_select_alibaba(typed):
    from hermes_cli.model_switch import _parse_inline_provider_model, switch_model
    assert _parse_inline_provider_model(typed, "lmstudio") is None
    assert _parse_inline_provider_model(typed, "lmstudio", {"qwen": {"base_url": "https://user.example/v1"}}) == (
        "qwen", typed[5:])
    if "/" in typed:
        result = switch_model(typed, "lmstudio", "other", current_base_url="http://127.0.0.1:1/v1", probe_catalog=False)
        assert (result.target_provider, result.new_model) == ("lmstudio", typed), result.error_message


def test_openai_is_accepted_as_a_provider_but_not_as_a_model_prefix():
    from hermes_cli.model_switch import _parse_inline_provider_model
    from hermes_cli.providers import normalize_host_provider, normalize_provider
    assert normalize_provider("openai") == "openrouter"
    assert normalize_host_provider("openai") == "openai"
    for current in ("openrouter", "anthropic"):
        assert _parse_inline_provider_model("openai/gpt-5.5", current) is None
