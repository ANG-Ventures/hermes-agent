"""HX020: every reader of a fallback entry's key takes it with its endpoint, today's and the next one added."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from scripts.code_health.config import RULES_BY_ID, _matches
from scripts.code_health.gitio import tracked_files
from scripts.code_health.py_rules import CHECKERS, Ctx
from scripts.code_health.py_rules_entry_key import KEY_READERS

ROOT = Path(__file__).resolve().parents[2]
NAMES = (*KEY_READERS, "explicit_api_key")   # every flagged line has one of them


def _names_a_reader(source: str) -> bool:
    return any(name in source for name in NAMES)


def _lines(source: str) -> list[int]:
    return sorted(CHECKERS["HX020"](ast.parse(source), Ctx()))


@pytest.mark.parametrize("source", [
    # The shapes the six readers had before pair_entry_key.
    "def walk(fb):\n build(fb['provider'], explicit_api_key=resolve_entry_api_key(fb))",
    "def route(entry):\n key = fallback_config.resolve_entry_api_key(entry)",
    "def kwargs(entry):\n if key := resolve_entry_api_key(entry): pass",
    "def resolve(entry):\n build(explicit_api_key=entry.get('api_key'))",
    "def resolve(entry):\n build(explicit_api_key=entry['api_key'] or None)",
    "def resolve(entry):\n kwargs['explicit_api_key'] = entry['api_key']",
    "def resolve(entry):\n return {'explicit_api_key': entry.get('api_key')}",
    # An allowed reader may not send the key either, and a pairing elsewhere does not cover this function.
    "def bind_route_entry(entry):\n build(explicit_api_key=resolve_entry_api_key(entry))",
    "def outer(entry):\n def inner(e): build(explicit_api_key=e.get('api_key'))\n e = pair_entry_key(entry, 'x')",
])
def test_an_unpaired_key_is_flagged(source):
    assert _lines(source) == [2]
    assert _names_a_reader(source)   # the tree walk below parses only such files


@pytest.mark.parametrize("source", [
    "def walk(fb):\n route = pair_entry_key(fb, 'x')\n build(explicit_api_key=route.get('api_key'))",
    "def walk(fb):\n if (fb := pair_entry_key(fb, 'x')) is None: return\n build(explicit_api_key=fb['api_key'])",
    "def walk(fb):\n route = aux.own_route_entry(fb, 'x')\n kwargs['explicit_api_key'] = route['api_key']",
    "def bind_route_entry(agent, entry):\n agent.key = resolve_entry_api_key(entry) or None",
    "def launch(key):\n build(explicit_api_key=key)",
])
def test_a_paired_allowed_or_unrelated_read_passes(source):
    assert _lines(source) == []


def test_every_reader_in_the_tree_is_paired():
    rule = RULES_BY_ID["HX020"]
    # Parsing all 17,900 files ran past 60 s on a busy runner; a few dozen name a reader.
    readers = {
        path: source for path in tracked_files(ROOT, None)
        if path.endswith(".py") and not _matches(path, rule.exclude) and (ROOT / path).is_file()
        and _names_a_reader(source := (ROOT / path).read_text(encoding="utf-8-sig"))}
    assert "agent/auxiliary_chain_entry.py" in readers   # the module that defines the reader
    unpaired = [f"{path}:{line}" for path, source in readers.items() for line in _lines(source)]
    assert not unpaired, f"{rule.title}: {unpaired}\n{rule.fix}"
