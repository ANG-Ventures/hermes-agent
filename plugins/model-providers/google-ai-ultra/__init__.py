"""Google AI Ultra plan provider (``google-ai-ultra``) from the vendored official ``google`` plugin.

The plugin source lives unchanged in ``../_google_official/`` (NousResearch/hermes-official-plugins,
``google/`` at the sha in its ``VENDORED_FROM``; bump with ``scripts/vendor-google-plugin.sh <sha>``).
Discovery skips that ``_``-prefixed directory, and this shim registers ONLY ``google-ai-ultra`` from it:
the plugin's package ``__init__`` also registers its own ``gemini`` profile, which would replace this
fork's bundled ``plugins/model-providers/gemini`` for every home. So the vendored package is bound as
a bare package (no ``__init__`` executed) and only its ``account`` module is imported.

Family slots (t_d29fb2fd): ``google-ai-ultra/neon`` resolves through the registry slots to the bridge-style
id ``gemini-4-neon-high``, which this endpoint does not serve. The profile registered here wraps the vendored
one so an id ``<base>-(low|medium|high|xhigh)`` whose base is a listed model is sent as ``<base>``, with the
suffix as ``thinkingLevel`` unless the request carries an explicit effort, clamped to that model's own
levels (``gemini-4-carbon-xhigh`` -> ``high``). Every other id is sent unchanged.
"""

from __future__ import annotations

import dataclasses
import importlib
import re
import sys
import types
from pathlib import Path

from typing import Any

from providers import register_provider

VENDORED_PACKAGE = "_hermes_google_official"
VENDORED_DIR = Path(__file__).resolve().parent.parent / "_google_official"


def _vendored_package() -> types.ModuleType:
    pkg = sys.modules.get(VENDORED_PACKAGE)
    if pkg is None:
        pkg = types.ModuleType(VENDORED_PACKAGE, "Vendored official google plugin (no __init__ executed)")
        pkg.__path__ = [str(VENDORED_DIR)]
        pkg.__file__ = str(VENDORED_DIR / "__init__.py")
        pkg.__package__ = VENDORED_PACKAGE
        sys.modules[VENDORED_PACKAGE] = pkg
    return pkg


_vendored_package()
_account = importlib.import_module(f"{VENDORED_PACKAGE}.account")

_SLOT_SUFFIX = re.compile(r"(?P<base>.+)-(?P<level>low|medium|high|xhigh)", re.IGNORECASE)


def split_slot_id(model: Any) -> tuple[str, str] | None:
    """``(base id, level)`` for ``<listed base>-<level>``, else None (the id is sent as typed)."""
    from agent.reasoning_effort import bare_gemini_model_id

    match = _SLOT_SUFFIX.fullmatch(bare_gemini_model_id(model if isinstance(model, str) else "").strip())
    if match is None or match["base"].lower() not in _account._THINKING_LEVELS:
        return None
    return match["base"], match["level"].lower()


def _has_explicit_effort(reasoning_config: Any) -> bool:
    rc = reasoning_config if isinstance(reasoning_config, dict) else {}
    return rc.get("enabled") is False or bool(str(rc.get("effort") or "").strip())


def _slot_thinking_config(base: str, level: str) -> dict[str, Any] | None:
    return _account._thinking_config(base, {"enabled": True, "effort": level})


_client_class: type | None = None


def _slot_client_class() -> type:
    """The vendored client with the slot-id rewrite on its send path; built on first use because the
    transport module needs the app's HTTP stack, which discovery does not load."""
    global _client_class
    if _client_class is None:
        from _hermes_google_official.account_client import GoogleAccountClient

        class GoogleAccountSlotClient(GoogleAccountClient):
            def _create_chat_completion(self, *, model: str = "gemini-4-hydrogen", extra_body: Any = None,
                                        **kwargs: Any) -> Any:
                split = split_slot_id(model)
                if split is not None:
                    model = split[0]
                    extra = dict(extra_body) if isinstance(extra_body, dict) else {}
                    if not (extra.get("thinking_config") or extra.get("thinkingConfig")):
                        extra["thinking_config"] = _slot_thinking_config(*split)
                    extra_body = extra
                return super()._create_chat_completion(model=model, extra_body=extra_body, **kwargs)

        _client_class = GoogleAccountSlotClient
    return _client_class


class GoogleAccountSlotProfile(_account.GoogleAccountProfile):
    def create_client(self, **client_kwargs: Any) -> Any:
        allowed = {"api_key", "base_url", "default_headers", "timeout", "http_client"}
        return _slot_client_class()(**{k: v for k, v in client_kwargs.items() if k in allowed})

    def build_extra_body(self, *, session_id: str | None = None, **context: Any) -> dict[str, Any]:
        split = split_slot_id(context.get("model"))
        if split is None:
            return super().build_extra_body(session_id=session_id, **context)
        base, level = split
        if _has_explicit_effort(context.get("reasoning_config")):
            return super().build_extra_body(session_id=session_id, **{**context, "model": base})
        return {"thinking_config": _slot_thinking_config(base, level)}


google_ai_ultra = GoogleAccountSlotProfile(**{
    f.name: getattr(_account.google_ai_ultra, f.name)
    for f in dataclasses.fields(_account.google_ai_ultra) if f.init
})

register_provider(google_ai_ultra)
