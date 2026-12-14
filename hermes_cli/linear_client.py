"""Linear transport pieces shared by the kanban mirror sender and its provider-contract harness.

One copy of the three things both must get the same: the HTTP post that never follows a redirect,
the team pin checked before every mutation, and the read-back delay ladder (Linear's reads are not
read-your-writes consistent, so one read straight after a confirmed write proves nothing).
"""
from __future__ import annotations

import urllib.error
import urllib.request
from typing import Any, Callable, Container

# Measured live: a read made straight after a confirmed write has returned the row from before it.
# A read-back polls through these delays (seconds) and concludes only on what it is looking for.
READBACK_DELAYS = (0.0, 0.5, 1.0, 2.0, 4.0, 8.0, 16.0)


class TeamPinViolation(Exception):
    """A mutation would touch a team other than the pinned one, or an issue not ours."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect is returned as its own 3xx reply, never followed: following one would send
    the bearer token (or the client secret) to whatever host the redirect names."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D102
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def http_post(url: str, body: bytes, headers: dict[str, str], timeout: float = 60.0) -> tuple[int, dict, bytes]:
    """POST; an HTTP error status is returned, a transport failure raises."""
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with _OPENER.open(req, timeout=timeout) as resp:  # noqa: S310 - fixed https endpoint or loopback fake
            return resp.status, {k.lower(): v for k, v in resp.headers.items()}, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, {k.lower(): v for k, v in exc.headers.items()}, exc.read()


def check_team_pin(op: str, variables: dict, team_id: str, owned: Callable[[], Container[str]],
                   issue_id_ops: Container[str] = ("IssueUpdate", "IssueArchive")) -> None:
    """Refuse a mutation unless every team is ``team_id`` and every issue is in ``owned()``.

    ``owned`` is called only when the mutation names an issue, so the caller can read it fresh.
    A mutation that names neither a team nor an issue is refused too (nothing anchors it).
    """
    teams: list = []
    issues: list = []

    def walk(node: Any, key: str = "") -> None:
        if isinstance(node, dict):
            for k, v in node.items():
                walk(v, k)
        elif isinstance(node, list):
            for v in node:
                walk(v, key)
        elif key == "teamId":
            teams.append(node)
        elif key in ("issueId", "relatedIssueId"):
            issues.append(node)

    walk(variables)
    if op in issue_id_ops:
        issues.append(variables.get("id"))
    mine = owned() if issues else ()
    foreign_team = [t for t in teams if t != team_id]
    foreign_issue = [i for i in issues if i not in mine]
    if foreign_team or foreign_issue or not (teams or issues):
        raise TeamPinViolation(
            f"{op}: refused (teams off-pin={len(foreign_team)}, issues not owned={len(foreign_issue)}, "
            f"anchored={bool(teams or issues)})"
        )
