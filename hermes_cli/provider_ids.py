"""The one table of provider ids and the names people type for them.

``providers.ALIASES`` and the ``_PROVIDER_ALIASES`` of ``auth``, ``models_catalog_static`` and
``auth_commands`` are views of this table (:func:`alias_view`). Add an alias here, not in a view.

Two vocabularies meet here. ``id`` is Hermes's own id. ``catalog_id`` is the key ``HERMES_OVERLAYS``
and ``providers.get_provider`` use for the same provider, taken from models.dev; a lookup in either
goes through :func:`catalog_id`. This module imports nothing from Hermes, so any layer may read it.
"""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass
from typing import Optional


@dataclass(frozen=True)
class ProviderIds:
    """One provider's names. An id listed in its own ``aliases`` cannot be claimed by a plugin alias."""

    id: str
    catalog_id: str = ""             # "" = same as ``id``
    aliases: tuple[str, ...] = ()
    shorthand: tuple[str, ...] = ()  # vendor words accepted only as a typed provider, never as ``word/model``


PROVIDER_IDS: tuple[ProviderIds, ...] = (
    # A typed ``openai`` has always selected OpenRouter; ``openai/<model>`` is an aggregator slug.
    ProviderIds("openrouter", aliases=("or", "open-router"), shorthand=("openai",)),
    ProviderIds("zai", aliases=("glm", "z-ai", "z.ai", "zhipu")),
    ProviderIds("gemini", aliases=("google", "google-gemini", "google-ai-studio")),
    ProviderIds("vertex", aliases=("google-vertex", "vertex-ai", "gcp-vertex", "vertexai")),
    ProviderIds("xai", aliases=("x-ai", "x.ai", "grok")),
    ProviderIds("xai-oauth", aliases=("xai-oauth", "x-ai-oauth", "grok-oauth", "xai-grok-oauth")),
    ProviderIds("nvidia", aliases=("nim", "nvidia-nim", "build-nvidia", "nemotron")),
    # The two Kimi accounts share one catalogue entry.
    ProviderIds("kimi-coding", "kimi-for-coding", ("kimi", "moonshot", "kimi-for-coding")),
    ProviderIds("kimi-coding-cn", "kimi-for-coding", ("kimi-cn", "moonshot-cn")),
    ProviderIds("kimi-oauth", aliases=("kimi_oauth", "kimi-membership", "kimi-code-oauth")),
    ProviderIds("stepfun", aliases=("step", "stepfun-coding-plan")),
    ProviderIds("minimax-cn", aliases=("minimax-china", "minimax_cn")),
    ProviderIds("minimax-oauth", aliases=("minimax-portal", "minimax-global", "minimax_oauth")),
    ProviderIds("anthropic", aliases=("claude", "claude-code")),
    ProviderIds("openai-codex", aliases=("chatgpt", "chatgpt-codex")),
    ProviderIds("ai-gateway", "vercel", ("vercel", "aigateway", "vercel-ai-gateway")),
    ProviderIds("opencode-zen", "opencode", ("opencode", "zen")),
    ProviderIds("opencode-go", aliases=("go", "opencode-go-sub")),
    ProviderIds("kilocode", "kilo", ("kilo", "kilo-code", "kilo-gateway")),
    ProviderIds("deepseek", aliases=("deep-seek",)),
    ProviderIds("alibaba", aliases=("dashscope", "aliyun", "qwen", "alibaba-cloud")),
    ProviderIds("alibaba-coding-plan", aliases=("alibaba_coding", "alibaba-coding", "alibaba_coding_plan")),
    ProviderIds("qwen-oauth", aliases=("qwen-oauth", "qwen-portal", "qwen-cli")),
    ProviderIds("huggingface", aliases=("hf", "hugging-face", "huggingface-hub")),
    ProviderIds("novita", aliases=("novita-ai", "novitaai")),
    ProviderIds("xiaomi", aliases=("mimo", "xiaomi-mimo")),
    ProviderIds("tencent-tokenhub", aliases=("tencent", "tokenhub", "tencent-cloud", "tencentmaas")),
    ProviderIds("tencent-tokenplan", aliases=("tokenplan", "tencent-lkeap")),
    ProviderIds("bedrock", aliases=("aws", "aws-bedrock", "amazon-bedrock", "amazon")),
    ProviderIds("arcee", aliases=("arcee-ai", "arceeai")),
    ProviderIds("gmi", aliases=("gmi-cloud", "gmicloud")),
    ProviderIds("fireworks", aliases=("fireworks-ai", "fw")),
    ProviderIds("upstage", aliases=("solar",)),
    ProviderIds("actual", aliases=("actual-computer", "actualcomputer", "aci")),
    ProviderIds("nebius-token-factory",
                aliases=("nebius", "nebius-tokenfactory", "nebius-tf", "token-factory", "tokenfactory")),
    ProviderIds("lmstudio", aliases=("lmstudio", "lm-studio", "lm_studio")),
    ProviderIds("ollama-cloud", aliases=("ollama_cloud",)),
    # Local OpenAI-compatible servers route through the generic "custom" provider (#62213). Bare
    # "ollama" is the local server; the hosted one is "ollama-cloud".
    ProviderIds("custom", aliases=("ollama", "local", "vllm", "llamacpp", "llama.cpp", "llama-cpp")),
)

_ID_OF: dict[str, str] = {name: row.id for row in PROVIDER_IDS for name in (*row.aliases, *row.shorthand)}
_CATALOG_ID_OF: dict[str, str] = {row.id: row.catalog_id for row in PROVIDER_IDS if row.catalog_id}
_SHORTHAND: frozenset[str] = frozenset(word for row in PROVIDER_IDS for word in row.shorthand)


def provider_id(text: str) -> str:
    """Hermes's id for a typed provider name; an unknown name returns itself, lower case."""
    key = text.strip().lower()
    return _ID_OF.get(key, key)


def catalog_id(provider_id: str) -> str:
    """The ``HERMES_OVERLAYS`` / models.dev key of a Hermes provider id; defaults to the id."""
    return _CATALOG_ID_OF.get(provider_id, provider_id)


def id_of_catalog_key(name: str) -> str:
    """Hermes's id when *name* is a provider's catalogue key (``/model --provider kimi`` saves
    ``kimi-for-coding``); any other name returns itself."""
    own = provider_id(name)
    return own if catalog_id(own) == name else name


def is_shorthand(text: str) -> bool:
    """Whether *text* is a vendor word that names a provider only when typed as one."""
    return text.strip().lower() in _SHORTHAND


def alias_view(*, only: Optional[Collection[str]] = None, without: Collection[str] = (),
               shorthand: bool = False) -> dict[str, str]:
    """``{alias: id}`` for one layer. *only* / *without* name provider ids; *without* also takes single
    aliases. A layer leaves out the names it must not answer, so they reach its own next rung."""
    return {name: row.id for row in PROVIDER_IDS
            if row.id not in without and (only is None or row.id in only)
            for name in (*row.aliases, *(row.shorthand if shorthand else ())) if name not in without}
