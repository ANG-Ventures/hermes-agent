"""PHASE=agent_build_stages / prompt_build_stages: one line for slow builds, none for fast, fail-open."""

import logging
from types import SimpleNamespace
from unittest.mock import patch

import pytest

import agent.build_stage_clock as bsc
from agent.build_stage_clock import BuildStageClock, substage
from agent.system_prompt import build_system_prompt_parts
from tests.agent.test_system_prompt import _make_agent

_LOGGER = "agent.build_stage_clock"


def _phase_lines(caplog, phase):
    return [r.getMessage() for r in caplog.records
            if r.name == _LOGGER and r.getMessage().startswith(f"PHASE={phase} ")]


def _stage_field(line, name):
    """``{'wall': int, 'cpu': int}`` for stage ``name`` in a rendered line."""
    stages = line.split(" stages=", 1)[1]
    for part in stages.split(";"):
        stage, _, values = part.partition(":wall=")
        if stage == name:
            fields = dict(kv.split("=") for kv in ("wall=" + values).split(","))
            return {k: int(v) for k, v in fields.items()}
    raise AssertionError(f"stage {name!r} not in {line!r}")


@pytest.fixture
def prompt_env():
    with (
        patch("agent.prompt_builder.load_soul_md", return_value=""),
        patch("agent.prompt_builder.build_environment_hints", return_value=""),
        patch("agent.prompt_builder.build_context_files_prompt", return_value=""),
    ):
        yield


class _SteppedTime:
    """The clock module's ``time``, moved only by the test: a loaded host cannot stretch a stage."""

    def __init__(self):
        self.wall = self.cpu = 100.0

    def wait(self, seconds):  # another thread runs, or a sleep: wall without CPU
        self.wall += seconds

    def work(self, seconds):  # this thread computes: wall with CPU
        self.wall += seconds
        self.cpu += seconds


@pytest.fixture
def clock(monkeypatch):
    stepped = _SteppedTime()
    monkeypatch.setattr(bsc, "time", SimpleNamespace(
        perf_counter=lambda: stepped.wall, thread_time=lambda: stepped.cpu))
    return stepped


class TestClock:
    def test_slow_stage_logs_one_line_with_wall_and_cpu(self, caplog, monkeypatch, clock):
        monkeypatch.setattr(bsc, "SLOW_BUILD_S", 0.05)
        caplog.set_level(logging.INFO, logger=_LOGGER)
        clk = BuildStageClock("agent_build_stages").activate()
        clk.lap("fast")
        clock.wait(0.08)
        clk.lap("waiting")
        clock.work(0.08)
        clk.lap("working")
        clk.finish("sess1", platform="api_server")
        lines = _phase_lines(caplog, "agent_build_stages")
        assert len(lines) == 1
        line = lines[0]
        assert "session=sess1 platform=api_server total_ms=" in line
        waiting, working = _stage_field(line, "waiting"), _stage_field(line, "working")
        assert waiting["wall"] >= 70 and waiting["cpu"] < waiting["wall"] / 2
        assert working["wall"] >= 70 and working["cpu"] >= working["wall"] / 2
        assert bsc.active_clock() is None

    def test_fast_build_logs_nothing(self, caplog, clock):
        caplog.set_level(logging.INFO, logger=_LOGGER)
        clk = BuildStageClock("agent_build_stages").activate()
        clk.lap("a")
        clk.lap("b")
        clk.finish("sess2")
        assert _phase_lines(caplog, "agent_build_stages") == []

    def test_substage_sums_named_spans_and_drops_tiny_ones(self, caplog, monkeypatch, clock):
        monkeypatch.setattr(bsc, "SLOW_BUILD_S", 0.0)
        caplog.set_level(logging.INFO, logger=_LOGGER)
        clk = BuildStageClock("agent_build_stages").activate()
        for _ in range(2):
            with substage("tools.probe:slow"):
                clock.wait(0.02)
        with substage("tools.probe:tiny"):
            pass
        clk.lap("tools")
        clk.finish("s")
        (line,) = _phase_lines(caplog, "agent_build_stages")
        assert _stage_field(line, "tools.probe:slow")["n"] == 2
        assert "tools.probe:tiny" not in line

    def test_substage_without_active_clock_is_a_noop(self):
        assert bsc.active_clock() is None
        with substage("x"):
            value = 7
        assert value == 7

    def test_substage_propagates_block_errors_unchanged(self):
        clk = BuildStageClock("p").activate()
        with pytest.raises(KeyError):
            with substage("x"):
                raise KeyError("from the build")
        clk.finish(None)


class TestPromptBuild:
    def test_slow_skills_index_logs_one_line_naming_it(self, caplog, monkeypatch, prompt_env, clock):
        monkeypatch.setattr(bsc, "SLOW_BUILD_S", 0.05)
        caplog.set_level(logging.INFO, logger=_LOGGER)

        def slow_skills(_agent):
            clock.wait(0.1)
            return ""

        with patch("agent.system_prompt._skills_prompt", side_effect=slow_skills):
            build_system_prompt_parts(_make_agent(session_id="abc123", platform="api_server"))
        lines = _phase_lines(caplog, "prompt_build_stages")
        assert len(lines) == 1
        assert "session=abc123 platform=api_server" in lines[0]
        skills = _stage_field(lines[0], "skills_index")
        assert skills["wall"] >= 90 and "cpu" in skills
        for stage in ("identity", "guidance", "env_probe", "coding", "context_files", "memory", "plugins", "tail"):
            _stage_field(lines[0], stage)

    def test_a_fast_prompt_build_is_logged_too(self, caplog, prompt_env, clock):
        """With the slow ones alone nobody could tell how many of all builds were slow (t_23b7c3c2)."""
        caplog.set_level(logging.INFO, logger=_LOGGER)
        build_system_prompt_parts(_make_agent(session_id="fast"))
        assert len(_phase_lines(caplog, "prompt_build_stages")) == 1

    def test_timer_failures_do_not_change_the_build(self, caplog, prompt_env, monkeypatch):
        # The clock line carries the wall time; pin it so the three builds are byte-comparable.
        monkeypatch.setattr("agent.system_prompt._timestamp_line", lambda _agent: "Conversation started: fixed")
        agent = _make_agent(session_id="20260101_000000_x", session_start=None)
        expected = build_system_prompt_parts(agent)

        def boom(*_a, **_k):
            raise RuntimeError("clock broke")

        caplog.set_level(logging.INFO, logger=_LOGGER)
        # Clock reads fail from construction on.
        with patch.object(bsc, "_now", boom):
            assert build_system_prompt_parts(agent) == expected
        # Clock works, but emitting the line fails.
        with patch.object(bsc, "SLOW_BUILD_S", 0.0), patch.object(bsc.logger, "info", boom):
            assert build_system_prompt_parts(agent) == expected
        assert bsc.active_clock() is None


def test_registry_probe_records_into_active_clock(caplog, monkeypatch, clock):
    from tools import registry as reg

    monkeypatch.setattr(bsc, "SLOW_BUILD_S", 0.0)
    caplog.set_level(logging.INFO, logger=_LOGGER)

    def _slow_probe_for_stage_clock():
        clock.wait(0.03)
        return True

    clk = BuildStageClock("agent_build_stages").activate()
    assert reg._memo_check(_slow_probe_for_stage_clock, {}) is True
    clk.lap("tools")
    clk.finish("s")
    reg.invalidate_check_fn_cache()
    (line,) = _phase_lines(caplog, "agent_build_stages")
    probe = [p for p in line.split(" stages=", 1)[1].split(";") if "_slow_probe_for_stage_clock" in p]
    assert probe and probe[0].startswith("tools.probe:")
