#!/usr/bin/env python3
"""Name the commits a finished push:main CI run grades (t_3d6730bd).

push:main runs share one concurrency group, so while one runs only the newest later push stays
pending and the pushes between are cancelled with 0 jobs. Each finished run tests a tree that holds
them all. This prints that list: every commit after the previous finished main run, up to this one.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts.ci import flake_quarantine as fq  # noqa: E402

PAGE = 100


def previous_finished(api: fq.ApiLike, repo: str, created_at: str) -> dict | None:
    """The newest push:main CI run created before ``created_at`` that reached a verdict."""
    found: list[dict] = []
    for verdict in ("success", "failure"):
        found += api.get_json(
            f"repos/{repo}/actions/workflows/ci.yaml/runs?branch=main&event=push"
            f"&status={verdict}&created=<{created_at}&per_page=1")["workflow_runs"]
    return max(found, key=lambda run: run["created_at"], default=None)


def report(api: fq.ApiLike, repo: str, run_id: str) -> str:
    run = api.get_json(f"repos/{repo}/actions/runs/{run_id}")
    head = run["head_sha"]
    prev = previous_finished(api, repo, run["created_at"])
    if prev is None:
        return f"## Main commits graded by this run\n\nNo earlier finished main run; this one grades {head}.\n"
    diff = api.get_json(f"repos/{repo}/compare/{prev['head_sha']}...{head}?per_page={PAGE}")
    total, commits = diff["total_commits"], diff["commits"]
    lines = [
        "## Main commits graded by this run", "",
        f"{total} commits, {prev['head_sha'][:12]}..{head[:12]}. "
        f"Previous finished main run: [{prev['id']}]({prev['html_url']}) ({prev['conclusion']}).", "",
        *(f"- {c['sha'][:12]} {c['commit']['message'].splitlines()[0]}" for c in commits),
    ]
    if total > len(commits):
        lines.append(f"- and {total - len(commits)} more: {diff['html_url']}")
    return "\n".join(lines) + "\n"


if __name__ == "__main__":
    sys.stdout.write(report(fq.Api(os.environ.get("GH_TOKEN")), os.environ["REPO"], sys.argv[1]))
