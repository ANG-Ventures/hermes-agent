"""Tests for W3-TEMPORAL plugin-side temporal parsing (temporal_parse.py).

DST-boundary correctness is the load-bearing property: a query day in the
reference zone (PT) must resolve to the correct half-open [start,end) UTC window,
spanning 23h on spring-forward, 25h on fall-back, with an exact-midnight instant
landing in-day on the start side. Behavior contracts, not value snapshots.
"""

from datetime import date, datetime, timezone

import pytest

from plugins.memory.mem0.temporal_parse import (
    DEFAULT_TZ,
    created_at_in_window,
    parse_temporal_window,
)


def _iso(dt):
    return dt.isoformat()


# ---------------------------------------------------------------------------
# DST-correct day bounds — the digest-proven property (spring 23h / fall 25h).
# ---------------------------------------------------------------------------

def test_spring_forward_day_is_23h_window():
    """2026-03-08 PT (spring-forward): PT-midnight = 08:00Z, next = 07:00Z next day."""
    start, end = parse_temporal_window("notes on 2026-03-08")
    assert start == datetime(2026, 3, 8, 8, 0, tzinfo=timezone.utc)
    assert end == datetime(2026, 3, 9, 7, 0, tzinfo=timezone.utc)
    assert (end - start).total_seconds() == 23 * 3600


def test_fall_back_day_is_25h_window():
    """2026-11-01 PT (fall-back): PT-midnight = 07:00Z, next = 08:00Z next day."""
    start, end = parse_temporal_window("notes on 2026-11-01")
    assert start == datetime(2026, 11, 1, 7, 0, tzinfo=timezone.utc)
    assert end == datetime(2026, 11, 2, 8, 0, tzinfo=timezone.utc)
    assert (end - start).total_seconds() == 25 * 3600


def test_standard_day_is_24h_window():
    start, end = parse_temporal_window("notes on 2026-06-20")
    assert start == datetime(2026, 6, 20, 7, 0, tzinfo=timezone.utc)
    assert end == datetime(2026, 6, 21, 7, 0, tzinfo=timezone.utc)
    assert (end - start).total_seconds() == 24 * 3600


def test_exact_midnight_instant_lands_in_day_on_start_side():
    """Half-open [start,end): the exact PT-midnight UTC instant is IN-day; the next
    day's PT-midnight UTC instant is the first OUT-of-day instant."""
    start, end = parse_temporal_window("2026-06-20")
    # exact start instant (PT-midnight 06-20 → 07:00:00Z) is in-window
    assert created_at_in_window("2026-06-20T07:00:00+00:00", (start, end)) is True
    # one microsecond before start is out
    assert created_at_in_window("2026-06-20T06:59:59.999999+00:00", (start, end)) is False
    # last in-day instant (23:59:59.999999 PT = 06:59:59.999999Z next day) is in
    assert created_at_in_window("2026-06-21T06:59:59.999999+00:00", (start, end)) is True
    # exact end instant (PT-midnight 06-21 → 07:00:00Z) is OUT (half-open)
    assert created_at_in_window("2026-06-21T07:00:00+00:00", (start, end)) is False


# ---------------------------------------------------------------------------
# Expression coverage — the gold temporal stratum's phrasings.
# ---------------------------------------------------------------------------

REF = date(2026, 6, 24)  # fixed reference so relative expressions are deterministic


@pytest.mark.parametrize("query", [
    "What did I plan to capture during the Phase 2 test on June 20th?",
    "per my notes on June 20th",
    "back on the 20th",
    "on the 20th of June",
    "2026-06-20",
])
def test_june_20_variants_resolve_to_same_pt_day(query):
    win = parse_temporal_window(query, reference_date=REF)
    assert win is not None
    start, end = win
    assert start == datetime(2026, 6, 20, 7, 0, tzinfo=timezone.utc)
    assert end == datetime(2026, 6, 21, 7, 0, tzinfo=timezone.utc)


def test_explicit_date_beats_relative_word():
    """'yesterday's tests on the 21st' must resolve to the 21st, not yesterday."""
    win = parse_temporal_window(
        "What proxy did I use during yesterday's tests on the 21st?", reference_date=REF)
    start, end = win
    assert start == datetime(2026, 6, 21, 7, 0, tzinfo=timezone.utc)


def test_yesterday_relative_to_reference():
    win = parse_temporal_window("what did we change yesterday", reference_date=REF)
    start, end = win
    assert start == datetime(2026, 6, 23, 7, 0, tzinfo=timezone.utc)
    assert end == datetime(2026, 6, 24, 7, 0, tzinfo=timezone.utc)


def test_today_relative_to_reference():
    win = parse_temporal_window("anything from today", reference_date=REF)
    start, end = win
    assert start == datetime(2026, 6, 24, 7, 0, tzinfo=timezone.utc)
    assert end == datetime(2026, 6, 25, 7, 0, tzinfo=timezone.utc)


@pytest.mark.parametrize("asked,monday,sunday", [
    (REF, date(2026, 6, 15), date(2026, 6, 21)),                # a Wednesday
    (date(2026, 6, 21), date(2026, 6, 8), date(2026, 6, 14)),   # a Sunday: its own week is not over
    (date(2026, 6, 22), date(2026, 6, 15), date(2026, 6, 21)),  # a Monday
])
def test_last_week_is_the_calendar_week_before_as_hindsight_reads_it(asked, monday, sunday):
    """The days Hindsight v1.3.2's own query analyzer answers for the same question and day."""
    win = parse_temporal_window("what did we change last week", reference_date=asked)
    assert _pt_days(win) == (monday, sunday)


@pytest.mark.parametrize("query,first,last", [
    ("what did we change last week", date(2026, 6, 15), date(2026, 6, 21)),
    ("last week, on June 10th", date(2026, 6, 9), date(2026, 6, 11)),   # the 10th is what resolved
    ("what did we change yesterday", date(2026, 6, 22), date(2026, 6, 24)),
])
def test_padding_leaves_last_week_alone(query, first, last):
    assert _pt_days(parse_temporal_window(query, reference_date=REF, pad_days=1)) == (first, last)


def test_last_month_spans_previous_calendar_month():
    win = parse_temporal_window("what was decided last month", reference_date=REF)
    start, end = win
    # May 2026 (PT): 05-01 .. 05-31
    assert start == datetime(2026, 5, 1, 7, 0, tzinfo=timezone.utc)
    assert end == datetime(2026, 6, 1, 7, 0, tzinfo=timezone.utc)


def test_mid_june_is_days_11_to_20():
    win = parse_temporal_window("what was broken mid-June", reference_date=REF)
    start, end = win
    assert start == datetime(2026, 6, 11, 7, 0, tzinfo=timezone.utc)
    assert end == datetime(2026, 6, 21, 7, 0, tzinfo=timezone.utc)


def test_in_june_spans_whole_month():
    win = parse_temporal_window("what happened in June", reference_date=REF)
    start, end = win
    assert start == datetime(2026, 6, 1, 7, 0, tzinfo=timezone.utc)
    assert end == datetime(2026, 7, 1, 7, 0, tzinfo=timezone.utc)


def test_past_n_days():
    win = parse_temporal_window("anything from the past 3 days", reference_date=REF)
    start, end = win
    # prior 3 full days: 06-21 .. 06-23 inclusive (excludes today 06-24)
    assert start == datetime(2026, 6, 21, 7, 0, tzinfo=timezone.utc)
    assert end == datetime(2026, 6, 24, 7, 0, tzinfo=timezone.utc)


# ---------------------------------------------------------------------------
# Non-temporal queries must NOT produce a window (no false positives).
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("query", [
    "what is my postgres password",
    "how do I get into the media box remotely",
    "the host at 192.168.1.77",
    "",
    "what runs on the box Jellyfin is on",
])
def test_non_temporal_queries_return_none(query):
    assert parse_temporal_window(query, reference_date=REF) is None


def test_future_month_day_rolls_to_previous_year():
    """A month/day later than the reference resolves to last year (a past mention)."""
    win = parse_temporal_window("notes from December 25th", reference_date=REF)
    start, end = win
    assert start == datetime(2025, 12, 25, 8, 0, tzinfo=timezone.utc)  # PST = UTC-8


def test_bare_nth_not_yet_this_month_rolls_to_previous_month():
    win = parse_temporal_window("on the 30th", reference_date=date(2026, 6, 24))
    start, end = win
    # the 30th hasn't happened in June yet → May 30th
    assert start == datetime(2026, 5, 30, 7, 0, tzinfo=timezone.utc)


# ---------------------------------------------------------------------------
# created_at_in_window — suffix tolerance + bad input.
# ---------------------------------------------------------------------------

def test_created_at_in_window_tolerates_z_and_missing_offset():
    win = parse_temporal_window("2026-06-20")
    assert created_at_in_window("2026-06-20T12:00:00Z", win) is True
    # naive (no offset) treated as UTC
    assert created_at_in_window("2026-06-20T12:00:00", win) is True


def test_created_at_in_window_bad_input_is_false():
    win = parse_temporal_window("2026-06-20")
    assert created_at_in_window(None, win) is False
    assert created_at_in_window("", win) is False
    assert created_at_in_window("not-a-date", win) is False


def test_default_tz_is_pacific():
    assert DEFAULT_TZ == "America/Los_Angeles"


# ---------------------------------------------------------------------------
# t_d8fba4f2 parser rules: bare day bound to the named month, early/mid/late
# <Month> [year], <Month> <year>, and the one-day pad each side.
# ---------------------------------------------------------------------------

DEC9 = date(2026, 12, 9)  # the gold run's reference date


def _pt_days(win):
    """(first PT day, last PT day inclusive) of a window."""
    from datetime import timedelta
    from zoneinfo import ZoneInfo
    pt = ZoneInfo(DEFAULT_TZ)
    return win[0].astimezone(pt).date(), (win[1] - timedelta(microseconds=1)).astimezone(pt).date()


@pytest.mark.parametrize("query,first,last", [
    # the three questions that misparsed on t_a6f1e50d (date phrasing kept, subject replaced)
    ("Back in late June, what did the guard report (around the 21st)?", date(2026, 6, 21), date(2026, 6, 21)),
    ("As of mid-August 2026 (around the 16th), which job may fail?", date(2026, 8, 16), date(2026, 8, 16)),
    ("As of late September 2026 (around the 27th), what did the lane answer?",
     date(2026, 9, 27), date(2026, 9, 27)),
])
def test_bare_day_binds_to_the_month_named_in_the_question(query, first, last):
    assert _pt_days(parse_temporal_window(query, reference_date=DEC9)) == (first, last)


def test_bare_day_named_month_uses_the_written_year():
    win = parse_temporal_window("in June 2025, around the 3rd", reference_date=DEC9)
    assert _pt_days(win) == (date(2025, 6, 3), date(2025, 6, 3))


def test_bare_day_named_future_month_is_last_year():
    win = parse_temporal_window("December, around the 25th", reference_date=DEC9)
    assert _pt_days(win) == (date(2025, 12, 25), date(2025, 12, 25))


def test_bare_day_without_a_month_is_the_most_recent_past_such_day():
    assert _pt_days(parse_temporal_window("around the 21st", reference_date=DEC9)) == (
        date(2026, 11, 21), date(2026, 11, 21))
    assert _pt_days(parse_temporal_window("on the 5th", reference_date=DEC9)) == (
        date(2026, 12, 5), date(2026, 12, 5))


def test_named_month_day_after_reference_day_is_last_year():
    """Prism f7c49a05d3c2: on Dec 28, 'December, around the 30th' is 2025-12-30, not a future day."""
    win = parse_temporal_window("December, around the 30th", reference_date=date(2026, 12, 28))
    assert _pt_days(win) == (date(2025, 12, 30), date(2025, 12, 30))


def test_modal_may_is_not_the_month():
    """Prism 5af4b5eef73a: 'May I ...' is the modal verb; the bare 21st stays the most recent 21st."""
    win = parse_temporal_window("May I see the notes from the 21st?", reference_date=DEC9)
    assert _pt_days(win) == (date(2026, 11, 21), date(2026, 11, 21))
    win = parse_temporal_window("in May, around the 21st", reference_date=DEC9)
    assert _pt_days(win) == (date(2026, 5, 21), date(2026, 5, 21))


@pytest.mark.parametrize("query,first,last", [
    # Prism 5af4b5eef73a follow-up: a qualified May is always the month, pronoun after it or not
    ("late May it rained a lot", date(2026, 5, 21), date(2026, 5, 31)),        # early/mid/late
    ("early May we moved the rack", date(2026, 5, 1), date(2026, 5, 10)),
    ("mid-May they called back", date(2026, 5, 11), date(2026, 5, 20)),
    ("late May 2025 I think", date(2025, 5, 21), date(2025, 5, 31)),          # + year
    ("May 2026 we shipped it", date(2026, 5, 1), date(2026, 5, 31)),           # a year
    ("May 21 we met", date(2026, 5, 21), date(2026, 5, 21)),                   # a day number
    ("the 21st of May I think", date(2026, 5, 21), date(2026, 5, 21)),
    ("late May it rained, around the 27th", date(2026, 5, 27), date(2026, 5, 27)),  # bare day anchor
    ("May 2025 we said, around the 3rd", date(2025, 5, 3), date(2025, 5, 3)),
])
def test_qualified_may_is_always_the_month(query, first, last):
    assert _pt_days(parse_temporal_window(query, reference_date=DEC9)) == (first, last)


def test_earliest_month_anchors_the_bare_day_over_a_later_qualified_month():
    """Prism 78d174f98fae: a later 'late July' must not steal the bare day from 'June 2025'."""
    win = parse_temporal_window(
        "In June 2025, around the 3rd, what did we decide about the late July rollout?",
        reference_date=DEC9)
    assert _pt_days(win) == (date(2025, 6, 3), date(2025, 6, 3))


@pytest.mark.parametrize("query", [
    "May I see the notes?",              # bare modal May, no other date word
    "May we talk about the 3rd item?",
    "running late may slip the release",  # lowercase: the verb after an adverb
    "early may we start",
])
def test_bare_or_lowercase_may_is_not_a_window(query):
    assert parse_temporal_window(query, reference_date=DEC9, pad_days=1) is None


def test_lowercase_may_is_a_verb_not_the_month():
    win = parse_temporal_window("the job may fail on the 21st", reference_date=DEC9)
    assert _pt_days(win) == (date(2026, 11, 21), date(2026, 11, 21))


@pytest.mark.parametrize("query,first,last", [
    ("As of early July 2026", date(2026, 7, 1), date(2026, 7, 10)),
    ("what broke mid-July", date(2026, 7, 11), date(2026, 7, 20)),
    ("As of late August 2026", date(2026, 8, 21), date(2026, 8, 31)),
    ("late February 2028", date(2028, 2, 21), date(2028, 2, 29)),       # leap year end
    ("late Sept, 2025", date(2025, 9, 21), date(2025, 9, 30)),
    ("early December", date(2026, 12, 1), date(2026, 12, 10)),          # current month
    ("late December", date(2026, 12, 21), date(2026, 12, 31)),          # month has begun: this year
])
def test_early_mid_late_month(query, first, last):
    assert _pt_days(parse_temporal_window(query, reference_date=DEC9)) == (first, last)


def test_early_month_not_yet_begun_is_last_year():
    win = parse_temporal_window("early March", reference_date=date(2026, 2, 10))
    assert _pt_days(win) == (date(2025, 3, 1), date(2025, 3, 10))


@pytest.mark.parametrize("query,first,last", [
    ("under Ace's October 2026 ruling", date(2026, 10, 1), date(2026, 10, 31)),
    ("the saved November 2026 plan", date(2026, 11, 1), date(2026, 11, 30)),
    ("Dec, 2025 notes", date(2025, 12, 1), date(2025, 12, 31)),
])
def test_month_year_is_the_whole_month(query, first, last):
    assert _pt_days(parse_temporal_window(query, reference_date=DEC9)) == (first, last)


def test_specific_day_beats_month_part():
    """'late June 2026 (around June 29th)' is the 29th, not the last third."""
    win = parse_temporal_window("As of late June 2026 (around June 29th)", reference_date=DEC9)
    assert _pt_days(win) == (date(2026, 6, 29), date(2026, 6, 29))


def test_pad_days_widens_one_pt_day_each_side():
    """The PT/UTC edge: a row written 22:16 PT on 06-14 is 06-15 in UTC; 'June 15th' must reach it."""
    plain = parse_temporal_window("around June 15th", reference_date=DEC9)
    padded = parse_temporal_window("around June 15th", reference_date=DEC9, pad_days=1)
    assert _pt_days(plain) == (date(2026, 6, 15), date(2026, 6, 15))
    assert _pt_days(padded) == (date(2026, 6, 14), date(2026, 6, 16))
    assert created_at_in_window("2026-06-15T05:16:00+00:00", plain) is False
    assert created_at_in_window("2026-06-15T05:16:00+00:00", padded) is True


def test_pad_days_is_dst_correct_across_fall_back():
    """Padding 'November 2nd' reaches back over the 25h fall-back day 11-01 to PT-midnight 11-01."""
    start, end = parse_temporal_window("on November 2nd", reference_date=DEC9, pad_days=1)
    assert start == datetime(2026, 11, 1, 7, 0, tzinfo=timezone.utc)   # PDT midnight 11-01
    assert end == datetime(2026, 11, 4, 8, 0, tzinfo=timezone.utc)     # PST midnight 11-04


@pytest.mark.parametrize("query", [
    "what is the early access flag",
    "the late fee rule",
    "which mid-tier plan do I use",
    "how many rows: 2026 of them",
    "it may 2026 times retry",            # lowercase may + a number is still not a month
    "show me the 3rd result",
    "what does the job do",
])
def test_new_rules_do_not_window_questions_without_a_date(query):
    assert parse_temporal_window(query, reference_date=DEC9, pad_days=1) is None
