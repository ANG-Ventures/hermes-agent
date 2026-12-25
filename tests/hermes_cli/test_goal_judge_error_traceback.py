"""A judge that raised blocked cards with only ``judge error: AttributeError`` on record, so its cause had to
be guessed (t_fb9f2614, t_b61ffeec). The log must name where it was raised."""

import logging
from types import SimpleNamespace

from hermes_cli.goals import manager


def _broken_helper(*_args, **_kwargs):
    return SimpleNamespace().popen


def test_a_judge_error_logs_where_it_was_raised(monkeypatch, caplog):
    monkeypatch.setattr("hermes_cli.goal_judge_chain.chain_config", lambda timeout: None)
    monkeypatch.setattr(manager, "_call_goal_judge_llm", _broken_helper)
    with caplog.at_level(logging.INFO, logger=manager.logger.name):
        verdict = manager.judge_goal("goal", "report", timeout=1)
    assert verdict == ("continue", "judge error: AttributeError", False, None, True)
    assert "_broken_helper" in caplog.text
