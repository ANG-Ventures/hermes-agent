#!/usr/bin/env python3
# SCHEDULE: manual (the operator runs it on the dispatcher's host after a day of records.board_refs: shadow)
"""Count the board pin checks workers made in shadow (``records.board_refs``), from their run logs. Read-only.

Reads the logs of every board (``kanban/logs`` and ``kanban/boards/*/logs``, rotated files too) and prints
``checked N mismatches M`` for the last 24 h. N is the number of runs that printed the start check; M is the number
of runs whose file held another board, at the start or at a later open. Each mismatch is listed with its log.
Exit code: 0 when N > 0 and M = 0, else 1 (0 checks prove nothing).

    python3 scripts/kanban_board_pin_count.py [--hours 24] [--home <root home>]
"""
from __future__ import annotations

import argparse
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator, NamedTuple, Optional

RUN_BOUNDARY = "[hermes-kanban-run-boundary "      # kanban_db._RUN_BOUNDARY_PREFIX
# Whole lines only: a worker that quotes one of them in its output is not a check.
CHECKED = re.compile(r"^kanban: board pin checked at start, expected (\S+), file holds (\S+) "
                     r"\(records\.board_refs shadow, (\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ)\)$")
WARNED = re.compile(r"kanban: worker expected board brd_\S+, pinned file .+ holds brd_\S+ \(shadow\)$")


class Run(NamedTuple):
    log: Path
    checked: bool
    mismatch: Optional[str]


def _segments(log: Path) -> Iterator[list[str]]:
    """The lines of each run in one append-mode log."""
    lines: list[str] = []
    with log.open(encoding="utf-8", errors="replace") as stream:
        for line in stream:
            if line.startswith(RUN_BOUNDARY):
                yield lines
                lines = []
            elif "kanban: " in line:
                lines.append(line.rstrip())
    yield lines


def _run(log: Path, lines: list[str], since: float) -> Optional[Run]:
    """What one run says about its pin; None when it says nothing, or said it before ``since``."""
    check = next(filter(None, map(CHECKED.match, lines)), None)
    warned = next((line for line in lines if WARNED.search(line)), None)
    if check is None:       # a warning has no time of its own: the log was written to in the window
        return Run(log, False, warned) if warned else None
    at = datetime.strptime(check[3], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()
    if at < since:
        return None
    differs = check[2] not in (check[1], "None")    # a file without an id is let through, as the check does
    return Run(log, True, warned or (check[0] if differs else None))


def runs(home: Path, since: float) -> Iterator[Run]:
    root = home / "kanban"
    for logs in (root / "logs", *sorted(root.glob("boards/*/logs"))):
        for log in sorted(logs.glob("*.log*")):
            try:
                if log.stat().st_mtime < since:
                    continue
                found = [_run(log, lines, since) for lines in _segments(log)]
            except FileNotFoundError:       # rotated or removed meanwhile
                continue
            yield from filter(None, found)


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--hours", type=float, default=24.0)
    parser.add_argument("--home", type=Path, help="the board owner's home (default: this install's)")
    args = parser.parse_args(argv)
    home = args.home
    if home is None:
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        from hermes_cli.kanban_db import kanban_home
        home = kanban_home()
    found = list(runs(home, time.time() - args.hours * 3600))
    bad = [run for run in found if run.mismatch]
    for run in bad:
        print(f"{run.log}: {run.mismatch}")
    checked = sum(run.checked for run in found)
    print(f"checked {checked} mismatches {len(bad)}")
    return 0 if checked and not bad else 1


if __name__ == "__main__":
    sys.exit(main())
