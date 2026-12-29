"""skill_view calls and the characters they returned, per profile and day (read-only, prints only totals).

    python -m evals.skill_loads.report --days 14
    python -m evals.skill_loads.report --days 14 --profile default --profile daedalus --json

Made for a before/after comparison of ``skills.prompt_wording``. Each profile home has two stores and neither
answers alone, so both are read:

* ``blackbox/turns.db`` has the turns recorded in that home, subagents and background forks included: ``turns``
  and ``calls``. It cuts each result at 2,000 characters, so it cannot say what a load cost.
* ``state.db`` has the whole result text, but only of messages it kept: ``stored`` results and their ``chars``.
  Compaction copies a row, so a result counts once per session and call id, at its longest.

Neither contains the other. A background fork's messages are not kept, so a chat profile has ``calls`` above
``stored``; a worker that ran on another host may have only its messages imported, so its ``stored`` is above
``calls``. Compare one column with itself over time, and use ``calls_per_turn`` and ``chars_per_result`` when the
amount of work differs; ``chars`` is not the total for ``calls``.
``-`` means the store is missing or unreadable, never zero. Days are local time and today is partial.
A profile's new wording reaches new conversations (and a running one when its prompt is next rebuilt), so leave out
the day it was switched on.
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from collections.abc import Iterator
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path

TURNS_SQL = """
SELECT date(t.ts_start, 'unixepoch', 'localtime') AS day, COUNT(*),
       SUM((SELECT COUNT(*) FROM turn_tool_calls c WHERE c.turn_id = t.turn_id AND c.name = 'skill_view'))
FROM turns t WHERE t.ts_start >= ? GROUP BY day
"""
RESULTS_SQL = """
SELECT date(first_at, 'unixepoch', 'localtime') AS day, COUNT(*), SUM(chars) FROM (
    SELECT MIN(m.timestamp) AS first_at, MAX(LENGTH(COALESCE(m.content, ''))) AS chars
    FROM sessions s CROSS JOIN messages m ON m.session_id = s.id
    WHERE m.timestamp >= ? AND m.role = 'tool' AND m.tool_name = 'skill_view'
    GROUP BY m.session_id, COALESCE(m.tool_call_id, m.id)
) GROUP BY day
"""


def homes(root: Path) -> Iterator[tuple[str, Path]]:
    yield "default", root
    yield from ((p.name, p) for p in sorted((root / "profiles").glob("*")) if p.is_dir())


def by_day(db: Path, sql: str, since: float) -> dict[str, tuple[int, int]] | None:
    """``{day: (first count, second count)}``, or None when *db* cannot answer."""
    if not db.is_file() or not db.stat().st_size:
        return None
    try:
        with closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True, timeout=30)) as conn:
            return {day: (first, second or 0) for day, first, second in conn.execute(sql, (since,))}
    except sqlite3.Error as exc:
        print(f"warning: {db}: {exc}", file=sys.stderr)
        return None


def rows(root: Path, since: float, only: set[str] | None = None) -> list[dict]:
    out = []
    for name, home in homes(root):
        if only and name not in only:
            continue
        turns = by_day(home / "blackbox" / "turns.db", TURNS_SQL, since)
        results = by_day(home / "state.db", RESULTS_SQL, since)
        for day in sorted({*(turns or {}), *(results or {})}):
            n_turns, calls = (None, None) if turns is None else turns.get(day, (0, 0))
            stored, chars = (None, None) if results is None else results.get(day, (0, 0))
            out.append({"profile": name, "day": day, "turns": n_turns, "calls": calls, "stored": stored, "chars": chars,
                        "calls_per_turn": round(calls / n_turns, 3) if calls is not None and n_turns else None,
                        "chars_per_result": round(chars / stored) if chars is not None and stored else None})
    return out


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--root", type=Path, default=None, help="the default profile's home (default: this user's)")
    parser.add_argument("--days", type=int, default=14, help="calendar days to cover, today included")
    parser.add_argument("--profile", action="append", help="only this profile (repeatable)")
    parser.add_argument("--json", action="store_true", help="one JSON object per line")
    args = parser.parse_args()
    root = args.root
    if root is None:
        from hermes_constants import get_default_hermes_root
        root = get_default_hermes_root()
    midnight = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
    found = rows(root, (midnight - timedelta(days=args.days - 1)).timestamp(), set(args.profile or ()) or None)
    if args.json:
        for row in found:
            print(json.dumps(row))
        return 0
    columns = ("profile", "day", "turns", "calls", "calls_per_turn", "stored", "chars", "chars_per_result")
    print("\t".join(columns))
    for row in found:
        print("\t".join("-" if row[c] is None else str(row[c]) for c in columns))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
