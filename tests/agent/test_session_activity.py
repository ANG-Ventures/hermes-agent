"""Unit tests for the shared session activity observation contract."""

import sys

import pytest

from agent.session_activity import (
    ACTIVITY_DESCRIPTION_MAX,
    SESSION_ACTIVITY_HEARTBEAT_MIN_INTERVAL_SECONDS,
    ActivityProvenance,
    bound_activity_description,
    format_iteration_progress,
    normalize_activity_provenance,
)
from types import SimpleNamespace
from agent.session_activity import reset_session_activity_persist_window

@pytest.mark.parametrize(
    "max_iterations, expected",
    [
        (sys.maxsize, "iteration 3"),  # AIAgent's default: unbounded, so no ceiling is shown
        (None, "iteration 3"),
        (250, "iteration 3/250"),  # a real budget (e.g. delegation.max_iterations) keeps N/M
    ],
)
def test_format_iteration_progress_hides_unbounded_ceiling(max_iterations, expected):
    out = format_iteration_progress(3, max_iterations)
    assert out == expected
    assert str(sys.maxsize) not in out

def test_bound_activity_description_truncates():
    long = "x" * (ACTIVITY_DESCRIPTION_MAX + 80)
    out = bound_activity_description(long)
    assert len(out) == ACTIVITY_DESCRIPTION_MAX
    assert out.endswith("…")


def test_reset_session_activity_persist_window_clears_rate_limit():
    agent = SimpleNamespace(_session_activity_last_persist_mono=1234.5)
    reset_session_activity_persist_window(agent)
    # A cleared window must be due at ANY monotonic reading, including the
    # first seconds after host boot (monotonic() counts from boot).
    for now_mono in (0.0, 5.0, 59.9, 1_000_000.0):
        assert (
            now_mono - agent._session_activity_last_persist_mono
            >= SESSION_ACTIVITY_HEARTBEAT_MIN_INTERVAL_SECONDS
        )


def test_normalize_activity_provenance_defaults_to_unknown():
    assert normalize_activity_provenance(None) is ActivityProvenance.UNKNOWN
    assert normalize_activity_provenance("") is ActivityProvenance.UNKNOWN
    assert normalize_activity_provenance("not-a-real-source") is ActivityProvenance.UNKNOWN
    assert normalize_activity_provenance("agent.activity") is ActivityProvenance.UNKNOWN
    assert (
        normalize_activity_provenance(ActivityProvenance.AGENT_COMPRESSION)
        is ActivityProvenance.AGENT_COMPRESSION
    )
    assert (
        normalize_activity_provenance("agent.compression_timeout")
        is ActivityProvenance.AGENT_COMPRESSION_TIMEOUT
    )
