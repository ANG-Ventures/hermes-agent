"""A wake built in plugins/ names its kind, like one built in gateway/ (gateway/wake_kind.py)."""

from pathlib import Path

from tests.gateway.test_wake_kind_producer_contract import unlabeled_wake_producers


def test_every_plugin_wake_producer_names_its_kind():
    assert unlabeled_wake_producers(Path(__file__).resolve().parents[3] / "plugins") == []
