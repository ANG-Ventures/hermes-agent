"""Every serving id of a Claude family gets the same answer from the per-model runtime tables.

claude-mythos-5-2 joined the registry on 2026-12-13 while the always-thinking list still named only
claude-mythos-5-1, so a thinking-off turn on 5-2 sent ``thinking: disabled`` and got HTTP 400
(t_837dca62). The tables are keyed by id substrings, so a new row of a family that has special
handling is missed silently. This test groups the registry's serving Anthropic rows (active or
retiring) by family and fails when two of them disagree on a table.

The rows come from ``tests/fixtures/model_registry_anthropic_rows.json``, a copy of hermes-home's
``config/model-registry.json`` (the suite never reads the live home). Run this file as a script with
the real registry path to check it and to see which rows the copy is missing.
"""
from __future__ import annotations

import json
import sys
from collections import defaultdict
from pathlib import Path

import pytest

from agent.anthropic_adapter import _accepts_forced_tool_choice, _accepts_thinking_disable
from agent.reasoning_timeouts import get_reasoning_stale_timeout_floor

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "model_registry_anthropic_rows.json"
SERVING = ("active", "retiring")

#: table name -> verdict for one id. Both are keyed by id substrings.
TABLES = {
    "thinking disable accepted (anthropic_adapter._MANDATORY_THINKING_CLAUDE_SUBSTRINGS)": _accepts_thinking_disable,
    "stale-stream floor (reasoning_timeouts._REASONING_STALE_TIMEOUT_FLOORS)": get_reasoning_stale_timeout_floor,
    "forced tool_choice accepted (anthropic_adapter._NO_FORCED_TOOL_CHOICE_CLAUDE_SUBSTRINGS)": _accepts_forced_tool_choice,
}

#: Tables whose answer differs by release on purpose (Fable 5 accepts a forced tool, Fable 5.2
#: refuses it). For these only spellings of one release must agree, never two releases.
PER_RELEASE = {
    "forced tool_choice accepted (anthropic_adapter._NO_FORCED_TOOL_CHOICE_CLAUDE_SUBSTRINGS)",
}


def _release(model_id: str) -> str:
    """``claude-mythos-5.2`` -> ``claude-mythos-5-2``: one key per release, however it is spelled."""
    return model_id.replace(".", "-")


def _family(model_id: str) -> str:
    """``claude-mythos-5-2`` -> ``mythos``. Registry rows do not all carry ``family``."""
    return model_id.split("-")[1]


def disagreements(rows: dict[str, str]) -> list[str]:
    """One line per (table, family) whose serving ids get different verdicts.

    A ``PER_RELEASE`` table is compared only across spellings of one release."""
    families: dict[str, list[str]] = defaultdict(list)
    for model_id, status in sorted(rows.items()):
        if model_id.startswith("claude-") and status in SERVING:
            families[_family(model_id)].append(model_id)
    out = []
    for table, verdict in TABLES.items():
        for family, ids in sorted(families.items()):
            groups: dict[str, list[str]] = defaultdict(list)
            for model_id in ids:
                groups[_release(model_id) if table in PER_RELEASE else family].append(model_id)
            for group, members in sorted(groups.items()):
                answers = {model_id: verdict(model_id) for model_id in members}
                if len(set(answers.values())) > 1:
                    out.append(f"{table}: {group} disagrees {answers}")
    return out


def _fixture_rows() -> dict[str, str]:
    return json.loads(FIXTURE.read_text())["models"]


def test_fixture_has_the_families_with_special_handling() -> None:
    rows = _fixture_rows()
    assert {_family(m) for m, s in rows.items() if s in SERVING} >= {"fable", "mythos", "opus"}


def test_every_serving_id_of_a_family_gets_the_same_table_answer() -> None:
    assert disagreements(_fixture_rows()) == []


@pytest.mark.parametrize("table", list(TABLES))
def test_a_new_row_missing_from_a_table_is_caught(table: str, monkeypatch) -> None:
    """The check itself: a table that names only the older id of a family is reported,
    and a retired sibling is not compared."""
    monkeypatch.setitem(TABLES, table, lambda m: m == "claude-zeta-1")
    if table in PER_RELEASE:
        # Per-release table: two spellings of one release must agree; two releases may differ.
        assert disagreements({"claude-zeta-1": "retiring", "claude-zeta-2": "active"}) == []
        monkeypatch.setitem(TABLES, table, lambda m: m == "claude-zeta-1-1")
        assert len(disagreements({"claude-zeta-1-1": "retiring", "claude-zeta-1.1": "active"})) == 1
    else:
        assert len(disagreements({"claude-zeta-1": "retiring", "claude-zeta-2": "active"})) == 1
    assert disagreements({"claude-zeta-1": "retired", "claude-zeta-2": "active"}) == []


def test_forced_tool_support_may_differ_across_releases() -> None:
    """Fable 5 accepts a forced tool and Fable 5.2 refuses it, by design (Prism c67be956dd6a)."""
    assert _accepts_forced_tool_choice("claude-fable-5") != _accepts_forced_tool_choice("claude-fable-5-2")
    assert disagreements({"claude-fable-5": "retiring", "claude-fable-5-2": "active"}) == []


if __name__ == "__main__":
    # python tests/agent/test_model_family_tables.py <hermes-home>/config/model-registry.json
    registry = json.loads(Path(sys.argv[1]).read_text())["models"]
    live = {k: v.get("status") for k, v in registry.items() if v.get("vendor") == "anthropic"}
    problems = disagreements(live)
    stale = sorted(m for m in live if live[m] in SERVING and _fixture_rows().get(m) != live[m])
    if stale:
        problems.append(f"{FIXTURE.name} is missing or differs on: {stale}")
    print("\n".join(problems) or "ok")
    sys.exit(1 if problems else 0)
