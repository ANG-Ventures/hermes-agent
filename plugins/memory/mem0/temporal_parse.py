"""Plugin-side temporal-expression parsing for Mem0 recall (W3-TEMPORAL).

Mirrors Hindsight's recency subset (spec §2.1): detect a temporal expression in a
query, resolve it to a ``created_at [start, end)`` UTC window, and hand it to the
recall path as a **filter+boost** over the over-fetched semantic candidate pool.

This is the τ_m (mention/learned time) axis only — ``created_at`` is the time we
learned a fact, which the W3 pre-req probe confirmed is mention-time-stable
(update preserves it; supersession stamps only ``superseded_by``). Bi-temporal
event-time (τ_s/τ_e) is deliberately deferred.

Why plugin-side, not a server ``created_at`` range filter: the self-hosted
``_build_filter_conditions`` only exposes ``gte``/``lte`` with a ``::numeric``
cast — it cannot express an ISO-8601 timestamp text-range — and the server-side
``reference_date`` path raises in sync ``search``. So the window is resolved here
and applied as a client-side re-rank/filter on the results ``/search`` already
returns (each result carries ``created_at``). No server change, no image rebuild.

Date math is the proven DST-correct PT-day → UTC bounds from the digest work:
a day ``d`` in the reference zone maps to
``[ tz_midnight(d) → UTC, tz_midnight(d+1) → UTC )`` via ``zoneinfo``, so
spring-forward days are 23h, fall-back days 25h, and an exact-midnight instant
lands in-day on the start side (half-open ``[start, end)``).

Stdlib only (re + datetime + zoneinfo) — no new plugin dependency.
"""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone
from typing import Optional, Tuple
from zoneinfo import ZoneInfo

# The reference zone for "a day". Ace's agent lives on Pacific time and the digest
# bounds are PT-day; this keeps "the 20th" meaning the human PT calendar day.
DEFAULT_TZ = "America/Los_Angeles"

UTCWindow = Tuple[datetime, datetime]  # [start, end) — both tz-aware UTC

_MONTHS = {
    "january": 1, "jan": 1, "february": 2, "feb": 2, "march": 3, "mar": 3,
    "april": 4, "apr": 4, "may": 5, "june": 6, "jun": 6, "july": 7, "jul": 7,
    "august": 8, "aug": 8, "september": 9, "sep": 9, "sept": 9, "october": 10,
    "oct": 10, "november": 11, "nov": 11, "december": 12, "dec": 12,
}
_MONTH_ALT = "|".join(sorted(_MONTHS, key=len, reverse=True))

# Explicit ISO date: 2026-06-20
_RE_ISO = re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b")
# "<Month> <day>" e.g. "June 20", "June 20th", "Jun 20"
_RE_MONTH_DAY = re.compile(
    r"\b(" + _MONTH_ALT + r")\s+(\d{1,2})(?:st|nd|rd|th)?\b", re.IGNORECASE)
# "<day> of <Month>" e.g. "20th of June", "21 of June"
_RE_DAY_OF_MONTH = re.compile(
    r"\b(\d{1,2})(?:st|nd|rd|th)?\s+of\s+(" + _MONTH_ALT + r")\b", re.IGNORECASE)
# "early / mid / late <Month> [year]" e.g. "mid-June", "late September 2026", "early Aug, 2026"
_RE_PART_MONTH = re.compile(
    r"\b(early|mid|late)[-\s]+(" + _MONTH_ALT + r")\b(?:,?\s+((?:19|20)\d{2})\b)?", re.IGNORECASE)
# "<Month> <year>" e.g. "October 2026", "Nov, 2026" (the whole month)
_RE_MONTH_YEAR = re.compile(r"\b(" + _MONTH_ALT + r"),?\s+((?:19|20)\d{2})\b", re.IGNORECASE)
# "May I / we / you ..." — the modal verb, not the month
_RE_MAY_MODAL = re.compile(r"\s+(?:i|we|you|they|he|she|it)\b", re.IGNORECASE)
# any month name, used only to anchor a bare "the 21st" to the month the question names
_RE_ANY_MONTH = re.compile(r"\b(" + _MONTH_ALT + r")\b(?:,?\s+((?:19|20)\d{2})\b)?", re.IGNORECASE)
# "in June" / "during June" (whole month)
_RE_IN_MONTH = re.compile(
    r"\b(?:in|during|throughout)\s+(" + _MONTH_ALT + r")\b", re.IGNORECASE)
# bare "the 20th" / "on the 21st" (day-of-month, month inferred from reference).
# Negative lookahead guards against ordinal-as-rank phrasing ("the 3rd result",
# "the 1st warning", "the 2nd item") — those are NOT day-of-month references and
# would otherwise silently promote memories from that calendar day. The excluded
# nouns are the common "Nth <thing>" enumerators; a real date use ("on the 21st",
# "the 21st we shipped") doesn't put one of these immediately after the ordinal.
_RE_THE_NTH = re.compile(
    r"\b(?:on\s+)?the\s+(\d{1,2})(?:st|nd|rd|th)\b"
    r"(?!\s+(?:result|item|one|time|place|step|warning|entry|entries|row|line|"
    r"example|option|answer|attempt|try|version|part|point|section|paragraph|"
    r"page|chapter|message|reply|replies|note|record|element|column|field|"
    r"results|items|times|places|steps|warnings|rows|lines|options|answers|"
    r"attempts|versions|parts|points|sections|paragraphs|pages|chapters|"
    r"messages|notes|records|elements|columns|fields)\b)",
    re.IGNORECASE,
)
# relative
_RE_YESTERDAY = re.compile(r"\byesterday\b", re.IGNORECASE)
_RE_TODAY = re.compile(r"\btoday\b", re.IGNORECASE)
_RE_LAST_WEEK = re.compile(r"\blast\s+week\b", re.IGNORECASE)
_RE_LAST_MONTH = re.compile(r"\blast\s+month\b", re.IGNORECASE)
_RE_PAST_N_DAYS = re.compile(r"\b(?:past|last)\s+(\d{1,2})\s+days?\b", re.IGNORECASE)


def _day_window(d: date, tz: ZoneInfo) -> UTCWindow:
    """[start, end) UTC for the reference-zone calendar day ``d``.

    DST-correct: maps tz-midnight(d) and tz-midnight(d+1) to UTC, so a
    spring-forward day spans 23h and a fall-back day 25h. Half-open: an instant
    at exactly tz-midnight lands in-day; tz-midnight(d+1) is the first out-of-day
    instant.
    """
    # Anchor both bounds to tz-midnight of the calendar day (NOT aware-datetime
    # + 24h, which is wall-clock 24h and the wrong instant across a DST fold).
    nxt = d + timedelta(days=1)
    start_local = datetime(d.year, d.month, d.day, tzinfo=tz)
    end_local = datetime(nxt.year, nxt.month, nxt.day, tzinfo=tz)
    return start_local.astimezone(timezone.utc), end_local.astimezone(timezone.utc)


def _span_window(d_start: date, d_end_inclusive: date, tz: ZoneInfo) -> UTCWindow:
    """[start, end) UTC spanning the reference-zone days ``d_start``..``d_end_inclusive``."""
    start, _ = _day_window(d_start, tz)
    _, end = _day_window(d_end_inclusive, tz)
    return start, end


def _clamp_day(year: int, month: int, day: int) -> Optional[date]:
    try:
        return date(year, month, day)
    except ValueError:
        return None


def parse_temporal_window(
    query: str,
    *,
    reference_date: Optional[date] = None,
    tz_name: str = DEFAULT_TZ,
    pad_days: int = 0,
) -> Optional[UTCWindow]:
    """Resolve the first temporal expression in ``query`` to a ``[start, end)`` UTC window.

    Returns None when no temporal expression is detected (the recall path then
    behaves exactly as before — no window, no boost).

    Precedence (most-specific / explicit first): explicit ISO date → "<Month>
    <day>" / "<day> of <Month>" → "the <N>th" → "early/mid/late <Month> [year]" →
    "<Month> <year>" → "in <Month>" → yesterday/today → past/last N days → last
    week → last month. Explicit date tokens win over relative words, so e.g.
    "yesterday's tests on the 21st" resolves to the 21st, not yesterday.

    ``reference_date`` anchors relative/bare-day expressions (defaults to today
    in the reference zone). ``tz_name`` is the calendar-day zone (default PT).
    ``pad_days`` widens the resolved window by that many reference-zone days on
    each side (a row written 22:07 PT on the 20th is the 21st in UTC, so the
    person's "the 21st" can name a row stamped on the 20th). "last week" is never
    widened: Hindsight reads those words as exactly Monday to Sunday.
    """
    if not query:
        return None
    tz = ZoneInfo(tz_name)
    if reference_date is None:
        reference_date = datetime.now(tz).date()
    window = _resolve_window(query, reference_date, tz)
    if window is None or pad_days <= 0:
        return window
    if _RE_LAST_WEEK.search(query) and window == _last_week(reference_date, tz):
        return window
    first = window[0].astimezone(tz).date() - timedelta(days=pad_days)
    last = window[1].astimezone(tz).date() - timedelta(days=1) + timedelta(days=pad_days)
    return _span_window(first, last, tz)


def _last_week(ref: date, tz: ZoneInfo) -> UTCWindow:
    """The calendar week before the one ``ref`` is in, Monday to Sunday."""
    monday = ref - timedelta(days=ref.weekday() + 7)
    return _span_window(monday, monday + timedelta(days=6), tz)


def _past_year(month: int, day: int, ref: date, year: Optional[str] = None) -> int:
    """The year of the most recent ``month``/``day`` on or before ``ref``, or ``year`` when written."""
    if year:
        return int(year)
    d = _clamp_day(ref.year, month, day) or date(ref.year, month, 1)
    return ref.year - 1 if d and d > ref else ref.year


def _month_match(rex: "re.Pattern", query: str, group: int,
                 qualifier: Optional[int] = None) -> Optional["re.Match"]:
    """First match of ``rex`` whose month word (``group``) is a month, not the verb "may".

    A capitalized "May" with an explicit qualifier is always the month: ``qualifier`` names
    the match group that holds it (early / mid / late, a written year), so "late May it
    rained" and "May 2026 we shipped" are May. Only a bare "May" is checked for the modal
    verb ("May I / we / you ..."). A lowercase "may" is never the month in these rules: it
    is the verb ("the job may fail on the 21st", "running late may slip the release",
    "it may 2026 times retry"), which keeps the no-date controls unwindowed.
    """
    for m in rex.finditer(query):
        word = m.group(group)
        if word.lower() != "may":
            return m
        if word != "May":
            continue
        if qualifier is not None and m.group(qualifier):
            return m
        if not _RE_MAY_MODAL.match(query, m.end(group)):
            return m
    return None


def _named_month(query: str) -> Optional[Tuple[int, Optional[str]]]:
    """(month, written year or None) for the first month the question names, else None.

    The earliest valid month in the question wins. A month with an early / mid / late
    qualifier is valid even as "May" followed by a pronoun ("late May it rained, around
    the 27th"); any other month word is valid unless it is the verb "may".
    """
    part = _month_match(_RE_PART_MONTH, query, 2, qualifier=1)
    word = _month_match(_RE_ANY_MONTH, query, 1, qualifier=2)
    if part and (word is None or part.start(2) <= word.start(1)):
        return _MONTHS[part.group(2).lower()], part.group(3)
    return (_MONTHS[word.group(1).lower()], word.group(2)) if word else None


def _resolve_window(query: str, ref: date, tz: ZoneInfo) -> Optional[UTCWindow]:
    # 1. explicit ISO date
    m = _RE_ISO.search(query)
    if m:
        d = _clamp_day(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        if d:
            return _day_window(d, tz)

    # 2. "<Month> <day>" or "<day> of <Month>"
    for rex, mo_idx, day_idx in ((_RE_MONTH_DAY, 1, 2), (_RE_DAY_OF_MONTH, 2, 1)):
        m = rex.search(query)
        if m:
            month = _MONTHS[m.group(mo_idx).lower()]
            day = int(m.group(day_idx))
            year = ref.year
            # a future month/day under the same year is most likely last year's mention
            d = _clamp_day(year, month, day)
            if d and d > ref:
                d = _clamp_day(year - 1, month, day)
            if d:
                return _day_window(d, tz)

    # 3. bare "the <N>th" — bound to the month the question names ("late September
    #    (around the 27th)"), else the most recent past such day-of-month
    m = _RE_THE_NTH.search(query)
    if m:
        day = int(m.group(1))
        named = _named_month(query)
        if named:
            month, year = named
            d = _clamp_day(_past_year(month, day, ref, year), month, day)
            if d:
                return _day_window(d, tz)
        d = _clamp_day(ref.year, ref.month, day)
        if d and d > ref:
            # day-of-month hasn't happened yet this month → previous month
            pm_year, pm_month = (ref.year, ref.month - 1) if ref.month > 1 else (ref.year - 1, 12)
            d = _clamp_day(pm_year, pm_month, day)
        if d:
            return _day_window(d, tz)

    # 4. "early / mid / late <Month> [year]" — days 1..10 / 11..20 / 21..end
    m = _month_match(_RE_PART_MONTH, query, 2, qualifier=1)
    if m:
        month = _MONTHS[m.group(2).lower()]
        year = _past_year(month, 1, ref, m.group(3))
        last_day = (date(year + (month == 12), (month % 12) + 1, 1) - timedelta(days=1)).day
        first, last = {"early": (1, 10), "mid": (11, 20), "late": (21, last_day)}[m.group(1).lower()]
        return _span_window(date(year, month, first), date(year, month, last), tz)

    # 4b. "<Month> <year>" — the whole month
    m = _month_match(_RE_MONTH_YEAR, query, 1, qualifier=2)
    if m:
        month, year = _MONTHS[m.group(1).lower()], int(m.group(2))
        last = date(year + (month == 12), (month % 12) + 1, 1) - timedelta(days=1)
        return _span_window(date(year, month, 1), last, tz)

    # 5. "in <Month>" — the whole month
    m = _RE_IN_MONTH.search(query)
    if m:
        month = _MONTHS[m.group(1).lower()]
        year = ref.year
        if date(year, month, 1) > ref:
            year -= 1
        first = date(year, month, 1)
        last = date(year + (month == 12), (month % 12) + 1, 1) - timedelta(days=1)
        return _span_window(first, last, tz)

    # 6. yesterday / today
    if _RE_YESTERDAY.search(query):
        return _day_window(ref - timedelta(days=1), tz)
    if _RE_TODAY.search(query):
        return _day_window(ref, tz)

    # 7. "past/last N days" — the prior N full days (excludes today)
    m = _RE_PAST_N_DAYS.search(query)
    if m:
        n = int(m.group(1))
        if n >= 1:
            return _span_window(ref - timedelta(days=n), ref - timedelta(days=1), tz)

    # 8. "last week" — the calendar week before this one, Monday to Sunday. Hindsight reads the
    #    words so wherever no window is sent to it (the automatic recall); "last 7 days" is rule 7.
    if _RE_LAST_WEEK.search(query):
        return _last_week(ref, tz)

    # 9. "last month" — the previous calendar month
    if _RE_LAST_MONTH.search(query):
        pm_year, pm_month = (ref.year, ref.month - 1) if ref.month > 1 else (ref.year - 1, 12)
        first = date(pm_year, pm_month, 1)
        last = date(ref.year, ref.month, 1) - timedelta(days=1)
        return _span_window(first, last, tz)

    return None


def _parse_utc(stamp: Optional[str]) -> Optional[datetime]:
    """An ISO-8601 string as aware UTC (no offset = UTC); None when missing or unparseable."""
    s = str(stamp or "").strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
        return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return None


def local_now(tz_name: str) -> str:
    """This moment in ``tz_name`` as ISO-8601 with its offset; in UTC when the zone is unknown."""
    now = datetime.now(timezone.utc)
    try:
        now = now.astimezone(ZoneInfo(tz_name))
    except (KeyError, ValueError, OSError):
        pass
    return now.isoformat(timespec="seconds")


def local_date(stamp: Optional[str], tz_name: str) -> str:
    """The calendar day of an ISO-8601 string in ``tz_name``, YYYY-MM-DD; "" when it has none."""
    dt = _parse_utc(stamp)
    if dt is None:
        return ""
    try:
        return dt.astimezone(ZoneInfo(tz_name)).date().isoformat()
    except (KeyError, ValueError, OSError, OverflowError):  # an unknown zone: the UTC day
        return dt.date().isoformat()


def created_at_in_window(created_at: Optional[str], window: UTCWindow) -> bool:
    """True if an ISO-8601 ``created_at`` string falls in the half-open UTC window.

    Tolerant of the store's ``+00:00`` / ``-00:00`` / ``Z`` suffixes and a missing
    offset (treated as UTC). Unparseable / missing → False (out of window).
    """
    dt = _parse_utc(created_at)
    start, end = window
    return dt is not None and start <= dt < end
