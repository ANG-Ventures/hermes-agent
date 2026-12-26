#!/usr/bin/env python3
"""How many test slices the full suite needs so that each one runs about N seconds of tests.

    slice_target.py --seconds N --default 40

``Generate test slices`` in ci.yaml calls it for pull_request and push runs when the repo variable
CI_SLICE_SECONDS is set (t_3f9dff15). N is wall seconds of tests on GitHub's 4-CPU machine, without the
job's setup (about 45 s). The files' seconds come from test_durations.json, the same numbers the planner
packs by. Prints one integer: never fewer than the default, never more than _MAX_SLICES; the default itself
for a value that is not a positive number or when no durations were restored. Stdlib only.
"""

from __future__ import annotations

import argparse
import math
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
if __package__ in (None, ""):
    sys.path.insert(0, str(REPO_ROOT))

from scripts.run_tests_parallel import (
    _discover_files,
    _estimated_duration,
    _is_dedicated_lane_file,
    _load_durations,
)

#: Test workers of one slice on GitHub's machine: one per CPU.
_WORKERS = 4
#: The org runs at most 120 GitHub-hosted jobs at once.
_MAX_SLICES = 120


def slices_for(worker_seconds: float, seconds: str, default: int) -> int:
    try:
        target = float(seconds)
    except ValueError:
        return default
    if not (math.isfinite(target) and target > 0 and worker_seconds > 0):
        return default
    return max(default, min(_MAX_SLICES, math.ceil(worker_seconds / (target * _WORKERS))))


def suite_worker_seconds(repo_root: Path) -> float:
    """The full suite's test seconds on one worker; 0 when no durations were restored."""
    durations = _load_durations(repo_root)
    if not durations:
        return 0.0
    files = [f for f in _discover_files([repo_root / "tests"]) if not _is_dedicated_lane_file(f)]
    return sum(_estimated_duration(f, durations, repo_root) for f in files)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--seconds", required=True)
    parser.add_argument("--default", type=int, required=True)
    parser.add_argument("--repo-root", type=Path, default=REPO_ROOT)
    args = parser.parse_args(argv)
    total = suite_worker_seconds(args.repo_root)
    count = slices_for(total, args.seconds, args.default)
    print(f"Slice target: {args.seconds!r} s, suite {total:.0f} worker-seconds -> {count} slices", file=sys.stderr)
    print(count)
    return 0


if __name__ == "__main__":
    sys.exit(main())
