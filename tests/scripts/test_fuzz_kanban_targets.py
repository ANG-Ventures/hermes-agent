"""A short seeded pass of scripts/fuzz/kanban_targets.py: any card body parses, and a plain declaration line holds.

The long runs belong to hermes-home's weekly fuzz job; this keeps the targets file working against today's parsers.
"""

import importlib.util
from pathlib import Path

from hypothesis import HealthCheck, given, seed, settings

PATH = Path(__file__).resolve().parents[2] / "scripts" / "fuzz" / "kanban_targets.py"
spec = importlib.util.spec_from_file_location("fuzz_kanban_targets", PATH)
targets = importlib.util.module_from_spec(spec)
spec.loader.exec_module(targets)


@seed(560678)
@settings(max_examples=150, deadline=None, database=None, suppress_health_check=list(HealthCheck))
@given(targets.st.fixed_dictionaries({
    "declares": targets.st.sampled_from(sorted(targets.DECLARED)), "rest": targets.text}))
def test_any_card_body_parses_and_keeps_its_declaration(card):
    targets.check(card)


def test_the_check_sees_a_lost_declaration(monkeypatch):
    monkeypatch.setattr(targets.pool, "resolve_pin", lambda *_a: (None, None))
    try:
        targets.check({"declares": "host", "rest": ""})
    except ValueError as exc:
        assert "host: gpu-box" in str(exc)
    else:
        raise AssertionError("a lost host pin passed the check")
