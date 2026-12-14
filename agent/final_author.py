"""Who wrote a turn's final text: the model, or the runtime.

A surface that shows or speaks ``final_response`` (``message.complete.final_author``) must not
present a runtime-written failure account, notice, halt line or fallback as the model's answer.
The provenance is a value carried beside the text, never read from the text: the loop state holds
``final_author`` next to ``final_response``. Only the site that COMMITS a model-composed answer
(the turn-ending branch, not a candidate that is later abandoned) sets it to ``MODEL``; every
other assignment of the final text leaves or resets it to ``RUNTIME``, and any later rewrite by
the runtime or a plugin hook resets it. Unknown is ``RUNTIME`` (fail-closed): a false
``"runtime"`` is acceptable, a false ``"model"`` is the fault.
"""

from __future__ import annotations

from typing import Any

MODEL = "model"
RUNTIME = "runtime"


def model_author(agent: Any) -> str:
    """The label for text the active model just composed as its answer: ``MODEL``, unless the
    active provider is an adapter that writes or prefixes the answer itself. An ACP /
    external-process adapter (``agent/copilot_acp_client.py``) prepends its own refusal line and
    flattens refusal and cancellation into an ordinary ``stop``; that cannot be told apart once
    normalized, so every answer from such an adapter is ``RUNTIME``."""
    base_url = str(getattr(agent, "base_url", "") or "").strip().lower()
    if base_url.startswith("acp://"):
        return RUNTIME
    provider = str(getattr(agent, "provider", "") or "")
    try:
        from hermes_cli.runtime_provider_backends import _is_external_process_provider
        if _is_external_process_provider(provider):
            return RUNTIME
    except Exception:
        return RUNTIME
    return MODEL
