"""Hindsight reads "last week" and "yesterday" from the user's day, not from the UTC one."""

from datetime import datetime, timezone

import pytest

from plugins.memory.mem0 import temporal_parse
from tests.plugins.memory import test_mem0_hindsight_backend as backend
from tests.plugins.memory.test_mem0_hindsight_backend import _auto_recall, _call, _recalls

stores, make = backend.stores, backend.make   # its fixtures


@pytest.fixture(autouse=True)
def sunday_evening(monkeypatch):
    """Sunday 20:00 in Los Angeles, which is Monday in UTC."""
    class Sunday(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 6, 22, 3, 0, tzinfo=timezone.utc).astimezone(tz)
    monkeypatch.setattr(temporal_parse, "datetime", Sunday)


def test_the_tool_and_the_automatic_recall_mean_the_same_week(stores, make):
    """The tool sends exactly that week; the automatic recall sends no window, so it says what time it is."""
    _, hs, _ = stores
    p = make("hindsight", temporal_search=True)
    _call(p, "memory_search", query="what did we change last week")
    _auto_recall(p, "what did we change on the NAS last week")
    tool, automatic = _recalls(hs)
    assert tool["temporal_window"] == {"start": "2026-06-08T07:00:00+00:00", "end": "2026-06-15T07:00:00+00:00"}
    assert "temporal_window" not in automatic
    assert tool["query_timestamp"] == automatic["query_timestamp"] == "2026-06-21T20:00:00-07:00"


def test_an_unknown_zone_is_read_as_utc(stores, make):
    _, hs, _ = stores
    _auto_recall(make("hindsight", temporal_tz="Mars/Base"), "what did we change on the NAS last week")
    assert _recalls(hs)[0]["query_timestamp"] == "2026-06-22T03:00:00+00:00"


def test_mem0_is_not_sent_the_time_when_it_answers_instead(stores, make):
    """mem0 answers a search that has a reference_date with an error."""
    mem0, hs, _ = stores
    mem0.seed("row-1", "the NAS is at .10")
    hs.fail_status = 503
    p = make(recall="hindsight")
    assert "the NAS is at .10" in _auto_recall(p, "where is the NAS")
    assert _call(p, "memory_search", query="where is the NAS")["count"] == 1
    assert len(mem0.calls) == 2 and not any("reference_date" in c[2] for c in mem0.calls)
