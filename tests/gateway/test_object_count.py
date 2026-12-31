"""t_caf5855c: the gateway can log which objects it holds, and does not unless config.yaml asks for it."""
from __future__ import annotations

import functools
import logging
import re
import threading
from types import ModuleType, SimpleNamespace
from unittest.mock import MagicMock

import pytest

from gateway import object_count
from gateway.config import GatewayConfig, load_gateway_config
from gateway.run import GatewayRunner
from hermes_cli.config_defaults import DEFAULT_CONFIG
from tests.waiting import wait_until


class Leaked:
    def __init__(self) -> None:
        self.me = self


def _counts(line: str, field: str) -> dict[str, int]:
    listed = re.search(rf"\b{field}=(\S+)", line).group(1)
    return {name: int(count) for name, count in (item.rsplit(":", 1) for item in listed.split(",") if item != "-")}


@pytest.mark.parametrize("sample_max", [object_count.SAMPLE_MAX, 20_000])
def test_the_type_and_the_dict_shape_that_grew_are_named_with_their_number(monkeypatch, sample_max):
    monkeypatch.setattr(object_count, "SAMPLE_MAX", sample_max)
    held = [Leaked() for _ in range(200_000)]
    rows = [{"leak_role": [], "leak_content": []} for _ in range(200_000)]

    line = object_count.object_count_line()

    assert _counts(line, "types")[f"{__name__}.Leaked"] == pytest.approx(len(held), rel=0.2)
    assert _counts(line, "dict_shapes")["{leak_role|leak_content}"] == pytest.approx(len(rows), rel=0.2)


def test_types_allocated_in_turn_are_both_named(monkeypatch):
    in_turn = [found for _ in range(5_000) for found in (Leaked(), [])]
    monkeypatch.setattr(object_count, "SAMPLE_MAX", 5_000)
    monkeypatch.setattr(object_count.gc, "get_objects", lambda: list(in_turn))

    types = _counts(object_count.object_count_line(), "types")

    assert types == {f"{__name__}.Leaked": pytest.approx(5_000, rel=0.2), "list": pytest.approx(5_000, rel=0.2)}


def test_a_key_that_no_code_spells_out_is_not_logged(monkeypatch):
    person = "_".join(("ann", "example"))  # joined, so that this file does not spell it out
    held = [{"leak_role": [], person: []} for _ in range(5_000)]
    monkeypatch.setattr(object_count.gc, "get_objects", lambda: list(held))

    line = object_count.object_count_line()

    assert _counts(line, "dict_shapes") == {"{leak_role|?}": 5_000} and person not in line


def test_functions_that_wrap_each_other_are_each_read_once(monkeypatch):
    def outer():
        return "leak_outer"

    def inner():
        return "leak_inner"

    functools.update_wrapper(outer, inner)
    inner.__wrapped__ = outer
    module = ModuleType("wraps_in_a_circle")
    module.outer = outer
    monkeypatch.setattr(object_count, "sys", SimpleNamespace(modules={module.__name__: module}))

    assert object_count._words_in_code() == {"leak_outer", "leak_inner"}


@pytest.fixture
def start_with(tmp_path, monkeypatch):
    """A gateway with this config.yaml whose startup guards are armed."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    runners = []

    def start(yaml: str) -> GatewayRunner:
        (tmp_path / "config.yaml").write_text(yaml, encoding="utf-8")
        runner = object.__new__(GatewayRunner)
        runner.config = load_gateway_config()
        runner.config.loop_watchdog = False
        runner._start_loop_liveness_guards(MagicMock())
        runners.append(runner)
        return runner

    yield start
    for runner in runners:
        runner._stop_loop_liveness_guards()


def _threads() -> list[threading.Thread]:
    return [thread for thread in threading.enumerate() if thread.name == "object-count"]


@pytest.mark.parametrize("value", [None, "0", "-1", "often", "0.5"])
def test_nothing_is_counted_unless_config_yaml_asks(start_with, value):
    runner = start_with("" if value is None else f"gateway:\n  object_count_interval_hours: {value}\n")
    assert runner._object_counter is None and _threads() == []


def test_config_yaml_switches_it_on_and_the_stop_ends_it(start_with, monkeypatch, caplog):
    monkeypatch.setattr(object_count, "object_count_line", lambda: "PHASE=object_count probe")
    waits = []

    class Clock(threading.Event):
        def wait(self, timeout=None):
            waits.append(timeout)
            return super().wait(0.01)

    monkeypatch.setattr(object_count, "threading", SimpleNamespace(Event=Clock, Thread=threading.Thread))
    with caplog.at_level(logging.INFO, logger="gateway.object_count"):
        runner = start_with("gateway:\n  object_count_interval_hours: 2\n")
        wait_until(lambda: "PHASE=object_count probe" in caplog.text, timeout=30)
        runner._stop_loop_liveness_guards()
        wait_until(lambda: not _threads(), timeout=30)
    assert set(waits) == {7200.0} and runner._object_counter is None


def test_every_declared_default_is_off():
    assert DEFAULT_CONFIG["gateway"]["object_count_interval_hours"] == GatewayConfig().object_count_interval_hours == 0
