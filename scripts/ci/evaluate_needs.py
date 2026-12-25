#!/usr/bin/env python3
"""Evaluate results consumed by CI's all-checks-pass umbrella job."""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Mapping
from typing import Any


_ALLOWED_RESULTS = {"success", "skipped"}


def _expected_jobs(
    needs: Mapping[str, Mapping[str, Any]],
) -> dict[str, tuple[bool, str]]:
    detect = needs.get("detect", {}).get("outputs", {})
    guards = needs.get("repo-guards", {}).get("outputs", {})
    pull_request = detect.get("event_name") == "pull_request"
    python = detect.get("python") == "true"
    frontend = detect.get("frontend") == "true"

    def lane(name: str) -> bool:
        return detect.get(name) == "true"

    return {
        # Each tuple mirrors the job's `if:` in ci.yaml.
        "tests": (
            python or lane("e2e") or lane("e2e_upgrade"),
            "detect.outputs.python == 'true' or an E2E lane is selected",
        ),
        "lint": (python or frontend, "detect.outputs.python == 'true' or detect.outputs.frontend == 'true'"),
        # The only macOS/Windows coverage: a mis-gated `if:` must not drop it silently.
        "tests-os": (
            lane("hosted_os")
            and any(map(lane, ("os_tests", "desktop_updater", "e2e", "windows_install"))),
            "detect.outputs.hosted_os == 'true' and at least one tests-os child lane is selected",
        ),
        "bootstrap-installer": (
            detect.get("bootstrap") == "true",
            "detect.outputs.bootstrap == 'true'",
        ),
        "js-tests": (frontend, "detect.outputs.frontend == 'true'"),
        "docs-site": (
            detect.get("site") == "true",
            "detect.outputs.site == 'true'",
        ),
        # Runs on every event: its steps carry the lane gates of the checks it folded
        # (history, contributors, uv.lock, lockfile diff, supply chain, Docker lint).
        "repo-guards": (True, "it runs on every event"),
        "review-labels": (
            pull_request
            and (
                detect.get("ci_review") == "true"
                or detect.get("mcp_catalog") == "true"
                or guards.get("critical_findings") == "true"
            ),
            "pull_request and a review-label trigger is true",
        ),
    }


def evaluate_needs(needs: Mapping[str, Mapping[str, Any]]) -> dict[str, str]:
    """Return jobs whose results must fail the umbrella gate."""
    violations = {}
    for name, info in needs.items():
        result = info["result"]
        if result not in _ALLOWED_RESULTS:
            violations[name] = (
                f"{name} concluded {result!r}; expected 'success' or 'skipped'"
            )

    for name, (expected, reason) in _expected_jobs(needs).items():
        if expected and needs.get(name, {}).get("result") == "skipped":
            violations[name] = (
                f"classifier inconsistency: {name} was skipped even though {reason}"
            )
    return violations


def main() -> int:
    needs = json.load(sys.stdin)
    # Emit compact {job_name: result} for the comment assembler.
    compact = {name: info["result"] for name, info in needs.items()}
    output = f"needs-json={json.dumps(compact)}"
    print(output)
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as fh:
        fh.write(output + "\n")

    failed = evaluate_needs(needs)
    for name, info in sorted(needs.items()):
        result = info["result"]
        icon = "✅" if name not in failed else "❌"
        print(f"{icon} {name}: {result}")
    if failed:
        for message in failed.values():
            print(f"::error::{message}")
        print(f"::error::{len(failed)} job(s) failed: {', '.join(failed)}")
        return 1
    print("All checks passed (or were skipped)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
