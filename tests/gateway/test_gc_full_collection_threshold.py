"""t_4060d18a: ``gateway.gc_full_collection_threshold`` reaches the collector, and its default changes nothing."""
from __future__ import annotations

import gc
from unittest.mock import MagicMock

import pytest

from gateway.config import GatewayConfig, load_gateway_config
from gateway.run import GatewayRunner
from hermes_cli.config_defaults import DEFAULT_CONFIG
from hermes_cli.mem_trim import DEFAULT_FULL_COLLECTION_THRESHOLD


@pytest.fixture
def start_with(tmp_path, monkeypatch):
    """Thresholds of the process after a gateway with this config.yaml armed its startup guards."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    found = gc.get_threshold()

    def start(yaml: str) -> tuple:
        gc.set_threshold(1900, 9, 11)  # not the interpreter's: a write of the default would show
        (tmp_path / "config.yaml").write_text(yaml, encoding="utf-8")
        runner = object.__new__(GatewayRunner)
        runner.config = load_gateway_config()
        runner.config.loop_watchdog = False
        runner._start_loop_liveness_guards(MagicMock())
        return gc.get_threshold()

    yield start
    gc.set_threshold(*found)


@pytest.mark.parametrize("yaml", ["", "gateway:\n  gc_full_collection_threshold: 10\n"])
def test_the_default_leaves_the_collector_alone(start_with, yaml):
    assert start_with(yaml) == (1900, 9, 11)


@pytest.mark.parametrize("yaml", [
    "gateway:\n  gc_full_collection_threshold: 1000\n",
    "gc_full_collection_threshold: 1000\n",
])
def test_config_yaml_sets_only_the_third_threshold(start_with, yaml):
    assert start_with(yaml) == (1900, 9, 1000)


@pytest.mark.parametrize("value", ["0", "-5", "true", "often", "null", "1.5"])
def test_a_value_that_makes_no_sense_leaves_the_collector_alone(start_with, value):
    assert start_with(f"gateway:\n  gc_full_collection_threshold: {value}\n") == (1900, 9, 11)


def test_a_huge_value_does_not_stop_the_gateway_from_starting(start_with):
    assert start_with("gateway:\n  gc_full_collection_threshold: 99999999999999\n") == (1900, 9, 1_000_000)


def test_every_declared_default_is_the_same():
    declared = DEFAULT_CONFIG["gateway"]["gc_full_collection_threshold"]
    assert declared == GatewayConfig().gc_full_collection_threshold == DEFAULT_FULL_COLLECTION_THRESHOLD
