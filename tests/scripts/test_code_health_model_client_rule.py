"""HX019: every model client construction passes the test-rig fence, today's and the next one added."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from scripts.code_health.config import RULES_BY_ID, _matches
from scripts.code_health.gitio import tracked_files
from scripts.code_health.py_rules import CHECKERS, Ctx
from scripts.code_health.py_rules_model_client import _SDKS, SDK_CLIENTS

ROOT = Path(__file__).resolve().parents[2]
# Every flagged call has one of these words in its file: a client class or loader is named after its SDK (or
# imported from it), and the third shape is ``create_client``. The tree walk parses only those files.
CLIENT_WORDS = (*_SDKS, "create_client")   # compared in lower case


def _lines(source: str) -> list[int]:
    lowered = source.lower()
    if not any(word in lowered for word in CLIENT_WORDS):
        return []
    return sorted(CHECKERS["HX019"](ast.parse(source), Ctx()))


@pytest.mark.parametrize("source", [
    "from openai import OpenAI\nOpenAI()",
    "from openai import AsyncOpenAI as Other\nOther()",
    "from openai import Client\nClient()",
    "import anthropic\nanthropic.Anthropic()",
    "import openai\nopenai.Client()",
    "sdk = 1\nkeep(sdk.AnthropicBedrock())",
    "x = 1\n_import_openai_client()(base_url=x)",
    "x = 1\nprofile.create_client(base_url=x)",
])
def test_an_unadmitted_construction_is_flagged(source):
    assert _lines(source) == [2]


@pytest.mark.parametrize("source", [
    "admit_model_client(OpenAI())",
    "served_model.install_llm_response_hook(sdk.Anthropic())",
    "admit_model_client(profile.create_client(base_url=1))",
    "import httpx\nhttpx.Client()",
    "from httpx import Client\nClient()",
    "isinstance(x, OpenAI)",
])
def test_an_admitted_or_unrelated_call_passes(source):
    assert _lines(source) == []


@pytest.mark.parametrize("sdk_name", ["openai", "anthropic"])
def test_the_rule_knows_every_client_class_the_sdk_exports(sdk_name):
    sdk = pytest.importorskip(sdk_name)
    base = sdk._base_client.BaseClient
    exported = {name for name in dir(sdk) if not name.startswith("_")
                and isinstance(getattr(sdk, name), type) and issubclass(getattr(sdk, name), base)}
    assert exported <= SDK_CLIENTS


def test_every_factory_in_the_tree_is_admitted():
    rule = RULES_BY_ID["HX019"]
    unadmitted = [
        f"{path}:{line}" for path in tracked_files(ROOT, None)
        if path.endswith(".py") and not _matches(path, rule.exclude) and (ROOT / path).is_file()
        for line in _lines((ROOT / path).read_text(encoding="utf-8-sig"))]
    assert not unadmitted, f"{rule.title}: {unadmitted}\n{rule.fix}"
