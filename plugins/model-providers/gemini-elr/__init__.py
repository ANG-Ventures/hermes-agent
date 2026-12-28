"""Deliberate Gemini API-credit provider; never an implicit gemini-bridge or ambient Gemini key route.

The lane is claude-pool ``gemini_credit_relay.py`` behind the loopback door on :18834: chat completions
only, one prepay key, caller token in ``GEMINI_ELR_KEY``. Same lane shape as the fleet's ``openai-elr``
user plugin, but declared through the SDK: core mirrors the profile into the auth, picker and overlay tables.

Loopback only: the relay-lane guard (``agent.fork_ext.relay_headers.require_loopback_lane``) refuses a ``GEMINI_ELR_BASE_URL`` on
another host before a client is built, so the caller key and the prompt never leave this machine.
"""

import os

from hermes_sdk import Plugin
from hermes_sdk.providers import ProviderProfile

plugin = Plugin()

NAME = "gemini-elr"
# Must match claude-pool gemini_credit_lane.py models() with premium off: the relay refuses anything else.
MODELS = ("gemini-3.8-flash", "gemini-3.5-flash-lite", "gemini-3.1-flash-lite")


class GeminiElrProfile(ProviderProfile):
    """Google Gemini API credits through the loopback credit relay."""

    def get_hostname(self) -> str:
        """No host claim: a loopback hostname would make URL inference read every local server as this lane."""
        return ""

    def normalize_model_id(self, model: str, *, api_key: str = "") -> str | None:
        """The relay's allowlist holds bare ids, so ``gemini-elr/<id>`` loses its lane prefix."""
        bare = model.removeprefix(NAME + "/")
        return bare if bare != model else None


plugin.provider(GeminiElrProfile(
    name=NAME, display_name="Google Gemini API credits",
    description="Explicit Gemini API-credit lane, one prepay key", api_mode="chat_completions", auth_type="api_key",
    env_vars=("GEMINI_ELR_KEY", "GEMINI_ELR_BASE_URL"),
    base_url=os.environ.get("GEMINI_ELR_BASE_URL", "").strip() or "http://127.0.0.1:18834/v1",
    # Metered credits: having the key set must not auto-select the lane or put it in the auxiliary fallback chain.
    ambient_credentials=True,
    # The list is the relay's fixed allowlist, as on openai-elr: no /models request.
    # Nor a doctor /models probe, which would carry the caller key to whatever GEMINI_ELR_BASE_URL names.
    supports_model_listing=False, supports_health_check=False,
    default_aux_model="gemini-3.1-flash-lite", fallback_models=MODELS,
))
