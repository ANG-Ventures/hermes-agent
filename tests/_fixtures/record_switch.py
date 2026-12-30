"""Record switches (``hermes_cli/record_switch.py``) look at config.yaml on every read in a test."""
from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _record_switches_look_every_time(monkeypatch):
    """A test writes config.yaml and reads its switch at once: no answer may be up to ``RECHECK_S`` old.
    tests/hermes_cli/test_record_switch.py overrides this one and tests the shipped value."""
    from hermes_cli import record_switch

    monkeypatch.setattr(record_switch, "RECHECK_S", 0)
