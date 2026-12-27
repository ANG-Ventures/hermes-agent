"""HX019: a model client built without passing the test-rig fence (``py_rules.CHECKERS``).

``agent.only_model_endpoint.admit_model_client`` can only refuse a client it is shown, so every
construction is written as its argument (or ``install_llm_response_hook``'s, which calls it). A
construction is a call of an OpenAI or Anthropic SDK client class (under any import alias), of what a
``..openai..()`` / ``..anthropic..()`` class loader returned, or of a provider profile's ``create_client``.
A client that speaks another wire (a subprocess, raw HTTP) calls ``require_model_endpoint`` itself.
"""

from __future__ import annotations

import ast
from collections.abc import Iterable

from scripts.code_health.py_ast import Ctx, _call_name

SDK_CLIENTS = frozenset({
    "OpenAI", "AsyncOpenAI", "AzureOpenAI", "AsyncAzureOpenAI", "BedrockOpenAI", "AsyncBedrockOpenAI",
    "Client", "AsyncClient",
    "Anthropic", "AsyncAnthropic", "AnthropicBedrock", "AsyncAnthropicBedrock", "AnthropicBedrockMantle",
    "AsyncAnthropicBedrockMantle", "AnthropicVertex", "AsyncAnthropicVertex", "AnthropicFoundry",
    "AsyncAnthropicFoundry", "AnthropicAWS", "AsyncAnthropicAWS", "AnthropicGoogleCloud", "AsyncAnthropicGoogleCloud",
})
# The SDKs' second names for their main class: too common a word to match without the module in front of it.
_GENERIC = frozenset({"Client", "AsyncClient"})
_SDKS = ("openai", "anthropic")
ADMITTERS = frozenset({"admit_model_client", "install_llm_response_hook"})


def _aliases(tree: ast.Module) -> set[str]:
    """Local names bound by ``from openai import OpenAI [as X]`` (either SDK), at any depth."""
    return {alias.asname or alias.name for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)
            and (node.module or "").split(".", 1)[0] in _SDKS for alias in node.names if alias.name in SDK_CLIENTS}


def _builds_client(call: ast.Call, aliases: set[str]) -> bool:
    if isinstance(call.func, ast.Call):  # ``_import_openai_client()(...)``
        loader = _call_name(call.func).rsplit(".", 1)[-1].lower()
        return any(sdk in loader for sdk in _SDKS)
    name = _call_name(call)
    owner, _, last = name.rpartition(".")
    if last in _GENERIC and not name.startswith(tuple(f"{sdk}." for sdk in _SDKS)):
        return name in aliases
    return name in aliases or last in SDK_CLIENTS or (last == "create_client" and bool(owner) and owner != "super()")


def unadmitted_model_client(tree: ast.Module, ctx: Ctx) -> Iterable[int]:
    aliases = _aliases(tree)
    calls = [node for node in ast.walk(tree) if isinstance(node, ast.Call)]
    admitted = {id(arg) for call in calls if _call_name(call).rsplit(".", 1)[-1] in ADMITTERS for arg in call.args}
    for call in calls:
        if id(call) not in admitted and _builds_client(call, aliases):
            yield call.lineno
