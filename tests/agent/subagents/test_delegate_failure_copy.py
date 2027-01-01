"""Subagent failure lines gloss the classified `failure_reason` instead of echoing the child's raw
exception, and always name the next step (/agents). Contract tests, not snapshots.
"""

from agent.kanban_turn_recovery import STORAGE_BUSY_REASON
from agent.subagents.progress import describe_subagent_failure, format_subagent_failure_line


def test_classified_reason_replaces_raw_exception_text():
    line = format_subagent_failure_line(
        "research pricing", "failed", error="Error code: 429 - {'error': 'rate limited'}",
        duration_seconds=12, failure_reason="rate_limit")
    assert ": rate limit. " in line
    assert "Error code" not in line and "429" not in line
    assert "/agents" in line


def test_a_busy_session_database_is_said_in_plain_words():
    raw = ("⚠️ The session database was busy: record_tool_attempt after 90s, PID 38049 (delegation-unit) held the "
           "write lock for 19s (_append_chunk)")
    line = format_subagent_failure_line(
        "wall tablets", "failed", error=raw, duration_seconds=2700, failure_reason=STORAGE_BUSY_REASON)
    assert "session database stayed busy" in line and "could not be saved" in line
    assert not any(token in line for token in ("PID", "_", "90s", "smaller task")), line
    assert "/agents" in line


def test_unclassified_failure_keeps_the_cleaned_error_as_cause():
    assert describe_subagent_failure(None, "Traceback...\nKeyError: 'x'") == "KeyError: 'x'"
    line = format_subagent_failure_line("g", "failed", error="KeyError: 'x'")
    assert "KeyError: 'x'" in line and "/agents" in line


def test_timeout_line_names_outcome_and_the_timeout_setting_without_duplicating_duration():
    raw = "Subagent timed out after 600s with 4 API call(s) completed — likely stuck on a slow API call."
    line = format_subagent_failure_line("scan the repo", "timeout", error=raw, duration_seconds=600)
    assert "delegation.child_timeout_seconds" in line
    assert line.count("600") == 0 and "10 min" in line
    assert "API call" not in line
