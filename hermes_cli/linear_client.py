"""Linear transport pieces shared by the kanban mirror sender and its provider-contract harness.

One copy of what both must get the same: the HTTP post that never follows a redirect, the
client-credentials token mint, the team pin checked before every mutation, the reading of a GraphQL
reply (rate limit, auth failure, redirect) and the hourly quota pacing.
"""
from __future__ import annotations

import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from dataclasses import dataclass
from typing import Any, Callable, Container, Optional


class TeamPinViolation(Exception):
    """A mutation would touch a team other than the pinned one, or an issue not ours."""


class TokenRefused(Exception):
    """The token endpoint refused the credentials (the message names only the HTTP status)."""


class TokenPaced(Exception):
    """The token endpoint answered 429: pacing, not refusal; try again after ``wait`` seconds."""

    def __init__(self, wait: float) -> None:
        super().__init__(f"token mint paced for {wait:.0f} s")
        self.wait = wait


class LinearOff(OSError):
    """The operator's kill file is there (``kanban_linear_switch``): nothing was sent. To a caller it is an outage."""


def _refuse_when_off() -> None:
    from hermes_cli import kanban_linear_switch as lsw
    if lsw.killed():
        raise LinearOff(lsw.reason(""))


def retry_after(headers: dict, default: float) -> float:
    """A numeric Retry-After in seconds, else ``default``."""
    value = headers.get("retry-after", "")
    return float(value) if value.replace(".", "", 1).isdigit() else default


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect is returned as its own 3xx reply, never followed: following one would send
    the bearer token (or the client secret) to whatever host the redirect names."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D102
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def http_post(url: str, body: bytes, headers: dict[str, str], timeout: float = 60.0) -> tuple[int, dict, bytes]:
    """POST; an HTTP error status (3xx included) is returned, a transport failure raises."""
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with _OPENER.open(req, timeout=timeout) as resp:  # noqa: S310 - fixed https endpoint or loopback fake
            return resp.status, {k.lower(): v for k, v in resp.headers.items()}, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, {k.lower(): v for k, v in exc.headers.items()}, exc.read()


def mint_token(token_url: str, client_id: str, client_secret: str) -> str:
    """Client-credentials token. Raises :class:`TokenPaced` on 429 (with its Retry-After),
    :class:`TokenRefused` on 400/401/403 or a 200 without a token, and OSError on anything else
    (a transient failure). Messages name only the HTTP status: an odd reply's body may carry a secret."""
    return mint_token_expiring(token_url, client_id, client_secret)[0]


def mint_token_expiring(token_url: str, client_id: str, client_secret: str) -> tuple[str, Optional[float]]:
    """:func:`mint_token` plus the reply's ``expires_in`` in seconds (None when absent or not a positive number)."""
    _refuse_when_off()
    form = urllib.parse.urlencode({"grant_type": "client_credentials", "client_id": client_id,
                                   "client_secret": client_secret, "scope": "read,write"}).encode()
    status, headers, raw = http_post(token_url, form, {"Content-Type": "application/x-www-form-urlencoded"})
    if status == 429:
        raise TokenPaced(retry_after(headers, 60.0))
    try:
        reply = json.loads(raw)
        token, expires = reply.get("access_token"), reply.get("expires_in")
    except (ValueError, AttributeError):
        token = expires = None
    if status in (400, 401, 403) or (status == 200 and not token):
        raise TokenRefused(f"token mint returned HTTP {status} (body not shown)")
    if status != 200:
        raise OSError(f"token mint returned HTTP {status} (body not shown)")
    ok = isinstance(expires, (int, float)) and not isinstance(expires, bool) and expires > 0
    return token, float(expires) if ok else None


def check_team_pin(op: str, variables: dict, team_id: str, owned: Container[str],
                   issue_id_ops: Container[str]) -> None:
    """Refuse a mutation unless every team is ``team_id`` and every issue is in ``owned``.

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
    foreign_team = [t for t in teams if t != team_id]
    foreign_issue = [i for i in issues if i not in owned]
    if foreign_team or foreign_issue or not (teams or issues):
        raise TeamPinViolation(
            f"{op}: refused (teams off-pin={len(foreign_team)}, issues not owned={len(foreign_issue)}, "
            f"anchored={bool(teams or issues)})"
        )


@dataclass
class Reply:
    status: int
    headers: dict
    data: Optional[dict]  # None: no readable GraphQL body (5xx, garbage): the outcome is unknown
    error: str  # the reply's error messages, lower-cased ('' when none)
    limited: bool  # 429 or RATELIMITED: pacing, send the same request again
    auth_failed: bool
    paths: frozenset = frozenset()  # the first path element (the alias) of every error that names one
    refused: frozenset = frozenset()  # those of ``paths`` whose error is about the input, a permission or a full issue


_REFUSED = {"FORBIDDEN", "INPUT_ERROR", "INVALID_INPUT"}
_FULL = re.compile(r"maximum of \d+ comments", re.IGNORECASE)


def _named(errors: list) -> frozenset:
    """The first path element (the alias) of every error that names one."""
    return frozenset(str(p[0]) for p in ((e or {}).get("path") for e in errors) if isinstance(p, list) and p)


def _refuses(e: Any) -> bool:
    return bool(e) and (str((e.get("extensions") or {}).get("code")) in _REFUSED
                        or bool(_FULL.search(str(e.get("message")))))


def graphql(post: Callable, url: str, token: str, op: str, query: str, variables: dict,
            timeout: float) -> Reply:
    """One GraphQL request. A transport failure (timeout, dropped connection) raises, and so does the kill file."""
    _refuse_when_off()
    body = json.dumps({"query": query, "variables": variables, "operationName": op}).encode()
    status, headers, raw = post(url, body, {"Content-Type": "application/json",
                                            "Authorization": f"Bearer {token}"}, timeout)
    try:
        payload = json.loads(raw) if status < 300 or 400 <= status < 500 else None
    except ValueError:
        payload = None
    payload = payload if isinstance(payload, dict) else None
    errors = (payload or {}).get("errors") or []
    codes = {str(((e or {}).get("extensions") or {}).get("code")) for e in errors}
    # An answer only from a successful HTTP status carrying data or GraphQL errors: anything else
    # (a 408 with ``{}``, a 4xx envelope) is an unknown outcome, never an empty result.
    answered = 200 <= status < 300 and payload is not None and (isinstance(payload.get("data"), dict) or bool(errors))
    return Reply(status, headers, (payload.get("data") or {}) if answered else None,
                 " ".join(str((e or {}).get("message")) for e in errors).lower(),
                 status == 429 or "RATELIMITED" in codes,
                 status in (401, 403) or bool(codes & {"AUTHENTICATION_ERROR", "FORBIDDEN", "UNAUTHENTICATED"}),
                 _named(errors), _named([e for e in errors if _refuses(e)]))


class Pacer:
    """A sliding one-hour window of requests and complexity points kept inside ``share`` of the
    quotas, plus Retry-After. ``cost`` is an estimate until the reply's X-Complexity replaces it."""

    def __init__(self, requests_per_hour: int, complexity_per_hour: int, share: float,
                 now: Callable[[], float] = time.monotonic) -> None:
        self.max_requests, self.max_points = requests_per_hour * share, complexity_per_hour * share
        self.now, self.sent, self.until = now, deque(), 0.0

    def wait(self, cost: int) -> float:
        now = self.now()
        while self.sent and self.sent[0][0] <= now - 3600:
            self.sent.popleft()
        over = len(self.sent) + 1 > self.max_requests or sum(c for _, c in self.sent) + cost > self.max_points
        return max(0.0, self.until - now, self.sent[0][0] + 3600 - now if over and self.sent else 0.0)

    def note(self, cost: int) -> None:
        self.sent.append([self.now(), cost])

    def reply(self, reply: Reply) -> None:
        if reply.headers.get("x-complexity", "").isdigit() and self.sent:
            self.sent[-1][1] = int(reply.headers["x-complexity"])
        self.until = max(self.until, self.now() + retry_after(reply.headers, 60.0 if reply.limited else 0.0))
