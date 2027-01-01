"""Re-evaluate kanban blocks whose premise is an external GitHub PR.

Only automatic PR park rows (``task_waits``) count. A merge satisfies pr_merged;
pr_deployed additionally requires ancestry in the mapped tree. The text of a
card is read once, when kanban_db_waits writes its rows, never here.

Harness safety
--------------
``gate_auto_resolved`` is a real state transition justified by real PR
evidence. A test or probe that stubs :func:`query_pr` holds a FABRICATED
oracle, and must therefore never be able to write that transition to a live
board. ``HERMES_HOME`` alone does not sandbox kanban — ``HERMES_KANBAN_DB``
outranks it (see :func:`hermes_cli.kanban_db.kanban_db_path`) — so a probe that
redirects only ``HERMES_HOME`` still resolves to production. On 2026-09-21 a
lock-timing probe did exactly that and wrote 20 ``gate_auto_resolved`` events
to the live board, falsely unblocking seven real cards.
:func:`assert_write_allowed` closes that: a non-default ``query_fn`` raises
:class:`SandboxEscape` instead of landing, unless isolation has been declared
POSITIVELY via ``HERMES_KANBAN_SANDBOX=1``. Containment is deliberately not the
test — the fleet exports ``HERMES_HOME=~/.hermes`` and the live board sits
inside it, so "the DB is under the declared home" is a relation production
already satisfies. It gates on ORACLE IDENTITY alone, never on a test-context
marker: the incident probe was a bare script that set no marker, so a
marker-gated guard would return before ever examining the oracle.
"""

from __future__ import annotations

import concurrent.futures
import json
import logging
import os
import re
import subprocess
import sqlite3
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable, Optional

from hermes_cli import kanban_db_waits as waits

_log = logging.getLogger(__name__)

# Per-tick hard cap on GitHub lookups. Cards past the budget are deferred to a
# later tick, not failed: the board keeps making progress without ever turning a
# 60-second tick into a rate-limit incident.
MAX_LOOKUPS_PER_TICK = 30

# How long a reversible (OPEN/CLOSED) state is reused before re-querying.
# MERGED is irreversible and is cached for the process lifetime instead.
CACHE_TTL_SECONDS = 300

_QUERY_TIMEOUT_SECONDS = 5
_CACHE_LIMIT = 2048

_OWNER_REPO = r"[A-Za-z0-9._-]+/[A-Za-z0-9._-]+"
# Full canonical PR URL. Matched first so its digits are never re-read as a
# bare ``#N``/``pull/N`` by the looser patterns below.
_URL_RE = re.compile(
    rf"https?://github\.com/({_OWNER_REPO})/pull/(\d+)",
    re.IGNORECASE,
)
# ``owner/repo#123`` — carries its own context.
_QUALIFIED_RE = re.compile(rf"\b({_OWNER_REPO})#(\d+)\b")
# Bare ``#123`` / ``pull/123`` — needs a repo context to be resolvable.
_BARE_RE = re.compile(r"(?:(?<![\w/#])#|\bpull/)(\d+)\b")

# Repo -> the LIVE tree its merges must reach before a deploy-premised card may
# resume. Keys are lowercased ``owner/repo``; values are ``~``-relative and are
# expanded at check time. A repo absent from this map is merge-only (the
# pre-t_289e8020 behaviour): there is no local tree whose HEAD means "live".
DEPLOY_TREES: dict[str, str] = {
    "ang-ventures/hermes-home": "~/.hermes",
    "ang-ventures/hermes-agent": "~/.hermes/runtime/hermes-agent",
}

# A card that names a deploy tree is claiming "the change must be LIVE", not
# merely merged. ``~/.hermes``, ``$HOME/.hermes`` and an absolute home path all
# count; the trailing guard rejects look-alikes such as ``~/.hermes-home``.
# Over-matching (a body naming ``~/.hermes/scripts/x.py``) only ever makes the
# gate STRICTER — it waits for the deploy — never looser.
_DEPLOY_TREE_MENTION_RE = re.compile(
    r"(?:~|\$HOME|\$\{HOME\}|/Users/[^/\s]+|/home/[^/\s]+)/\.hermes(?![\w-])"
)

# A block REASON that states the gate is a deploy. Reason only, never the body:
# a body saying "deploy the fix" is task prose, and treating it as a premise
# would pin every merge-gated card on an unmapped repo to a human forever.
_DEPLOY_WORD_RE = re.compile(r"\b(?:re)?deploy(?:ed|s|ing|ment)?\b", re.IGNORECASE)
# Explicit "no deploy needed" phrasing is the opposite claim; strip it first.
_NO_DEPLOY_RE = re.compile(
    r"\b(?:no|without(?:\s+a)?)\s+(?:re)?deploy(?:ment)?\b"
    r"|\b(?:re)?deploy(?:ment)?\s+(?:is\s+)?not\s+(?:needed|required)\b",
    re.IGNORECASE,
)

# A reason that reserves the unblock for a named owner. The gate must never
# override that claim, whatever the PR state (t_213f5d63, 04:54 PT 09-25:
# Apollo's own block "Apollo owns the unblock" was auto-unblocked 63 s later).
_OWNER_HELD_RE = re.compile(
    r"\b(?:apollo|ace|a\s+human|human|the\s+operator|operator|the\s+orchestrator)"
    r"\s+owns\s+the\s+unblock\b"
    r"|\bdo\s+not\s+auto[- ]?unblock\b"
    r"|\bonly\s+(?:apollo|ace|a\s+human|the\s+operator|the\s+orchestrator)"
    r"\s+(?:should|may|can|will)\s+unblock\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class PrRef:
    """One resolved PR reference: an explicit repo plus a number."""

    repo: str
    number: int

    def __str__(self) -> str:  # pragma: no cover - trivial
        return f"{self.repo}#{self.number}"


@dataclass(frozen=True)
class GateOutcome:
    """What the re-evaluator did (or deliberately did not do) for one card."""

    task_id: str
    action: str
    prs: tuple[str, ...] = ()
    detail: str = ""


@dataclass
class _CacheEntry:
    state: str
    sha: Optional[str]
    merged_at: Optional[str]
    fetched_at: float
    terminal: bool


@dataclass(frozen=True)
class _PrefetchResult:
    """Network results captured before the dispatcher takes its writer lock."""

    payloads: dict[tuple[str, int], Optional[dict]]
    capped: frozenset[tuple[str, int]]
    now: float
    # Per-key cause text for lookups that raised. Carried rather than logged so
    # the locked pass owns the ONE warning a failed lookup is allowed to emit.
    errors: dict[tuple[str, int], str] = field(default_factory=dict)
    # ``task_id -> (wait rows, None)``: a card whose waits changed after the
    # snapshot is skipped under the lock, not judged on stale answers.
    contexts: dict[str, tuple[tuple, Optional[str]]] = field(default_factory=dict)
    # ``(tree, merge_sha) -> is-ancestor-of-HEAD`` for every merged ref on a
    # deploy-premised card. ``git merge-base`` is a subprocess, so it is
    # answered HERE, outside the writer lock, like every other shell-out. A
    # key absent under the lock is "not verified this tick" and holds silently.
    deployed: dict[tuple[str, str], bool] = field(default_factory=dict)


# Process-lifetime cache keyed by ``(repo.lower(), number)``. MERGED is the
# only irreversible state and therefore the only process-lifetime entry;
# OPEN/CLOSED are reused for CACHE_TTL_SECONDS because GitHub permits reopen.
_CACHE: dict[tuple[str, int], _CacheEntry] = {}

def clear_cache() -> None:
    """Drop all cached PR states (tests; operator repair)."""
    _CACHE.clear()
    _DEPLOY_PROBE_STARVED.clear()


# ---------------------------------------------------------------------------
# Harness safety: a stubbed oracle may never write to a live board
# ---------------------------------------------------------------------------


class SandboxEscape(RuntimeError):
    """A fabricated-oracle write was aimed at a board outside the sandbox."""


def _in_test_context() -> bool:
    """True when this process is a pytest run or an explicitly-marked harness.

    ``PYTEST_CURRENT_TEST`` answers for the in-test phase; ``HERMES_IN_PYTEST``
    is the opt-in a bare probe script sets for itself. Either is sufficient —
    the guard is deliberately cheap to trip and cheap to satisfy.
    """
    return bool(
        os.environ.get("PYTEST_CURRENT_TEST")
        or os.environ.get("HERMES_IN_PYTEST")
    )


def _db_is_sandboxed() -> bool:
    """True only when isolation is POSITIVELY declared, never merely observed.

    Isolation has to be proven by a property a production process cannot
    satisfy. Two containment-based anchors were tried and both were satisfiable
    by the live board:

    * :func:`hermes_cli.kanban_db.kanban_home` — the SHARED kanban root, so the
      production DB sits under it by construction ("is this board internally
      consistent with its own root?" is always yes).
    * the DECLARED ``HERMES_HOME`` — the fleet exports
      ``HERMES_HOME=~/.hermes`` from ~20 installed launchd jobs and shell
      helpers, and the live ``kanban.db`` sits directly inside it. Measured
      2026-09-21 with no pins and no pytest marker: ``sandboxed=True``, a
      fabricated oracle ALLOWED on the real board.

    So containment is not evidence — any relation the live layout already
    satisfies can be reached by inheriting the ordinary fleet env. The predicate
    is instead the explicit opt-in the refusal message already prescribes,
    ``HERMES_KANBAN_SANDBOX=1`` (:func:`kanban_db.kanban_sandbox_enabled`),
    which no fleet component sets and which additionally makes every kanban path
    resolve from ``HERMES_HOME`` and ignore the ``HERMES_KANBAN_*`` pins.

    Containment under the declared ``HERMES_HOME`` is retained as a SECOND
    condition, not a substitute: the flag says "I intend to be isolated", the
    containment check confirms the resolution actually landed there.

    Fail CLOSED: a missing flag, an unset ``HERMES_HOME``, or any resolution
    error counts as not-sandboxed. A guard that cannot prove isolation must not
    grant it.
    """
    try:
        from hermes_cli import kanban_db as kb

        if not kb.kanban_sandbox_enabled():
            return False
        declared = os.environ.get("HERMES_HOME", "").strip()
        if not declared:
            return False
        target = Path(kb.kanban_db_path()).resolve(strict=False)
        root = Path(declared).expanduser().resolve(strict=False)
    except Exception:
        return False
    return target.is_relative_to(root)


def assert_write_allowed(
    query_fn: Optional[Callable] = None,
    *,
    deploy_fn: Optional[Callable] = None,
) -> None:
    """Refuse a gate mutation driven by a fabricated oracle on a live board.

    The one fact that matters is ORACLE IDENTITY: if ``query_fn`` is not the
    real :func:`query_pr`, whatever "MERGED" it reports is invented, and writing
    a ``gate_auto_resolved`` from it unblocks real cards on evidence that does
    not exist. That is provable without any cooperation from the harness.

    It is deliberately NOT preconditioned on a test marker. The 2026-09-21
    incident probe was a bare ``python probe.py`` that set neither
    ``PYTEST_CURRENT_TEST`` nor ``HERMES_IN_PYTEST``, so a guard gated behind
    :func:`_in_test_context` returns before it ever examines the oracle — i.e.
    it cannot stop the one shape it was written for. The marker survives only to
    enrich the refusal message.

    Production is untouched: the dispatcher passes ``None`` or the real
    ``gh``-backed oracle, both of which return immediately.
    """
    # A stubbed DEPLOY oracle fabricates the other half of the unblock
    # evidence ("merged AND live"), so it is held to the same identity test.
    deploy_real = deploy_fn is None or deploy_fn is _REAL_IS_DEPLOYED
    # The batched oracle is reached through the MODULE ATTRIBUTE ``query_prs``
    # (the dispatcher prefetch never receives it as an argument), so a probe
    # that rebinds ``kanban_pr_gate.query_prs`` fabricates verdicts while
    # ``query_fn`` still looks genuine. Hold it to the same identity test.
    batch_real = globals().get("query_prs") is _REAL_QUERY_PRS
    if (
        (query_fn is None or query_fn is _REAL_QUERY_PR)
        and deploy_real
        and batch_real
    ):
        return  # real oracles: the verdict is evidence, not fabrication.
    if _db_is_sandboxed():
        return
    try:
        from hermes_cli import kanban_db as kb

        resolved = str(kb.kanban_db_path())
    except Exception:  # pragma: no cover - diagnostic only
        resolved = "<unresolvable>"
    marker = (
        "this process IS marked as a test context"
        if _in_test_context()
        else "this process carries NO test marker (a bare probe script)"
    )
    try:
        from hermes_cli import kanban_db as kb

        opted_in = kb.kanban_sandbox_enabled()
    except Exception:  # pragma: no cover - diagnostic only
        opted_in = False
    why = (
        f"HERMES_KANBAN_SANDBOX is not set, so isolation was never declared "
        f"(resolved DB {resolved})"
        if not opted_in
        else f"resolved DB {resolved} is not inside the declared HERMES_HOME "
        f"root ({os.environ.get('HERMES_HOME') or '<unset>'})"
    )
    raise SandboxEscape(
        "kanban PR-gate: refusing to mutate a board with a STUBBED PR oracle. "
        f"{why}; {marker}. Containment alone is NOT proof of isolation — the "
        "fleet exports HERMES_HOME=~/.hermes and the live board sits inside "
        "it, so isolation must be declared positively. Set "
        "HERMES_KANBAN_SANDBOX=1 with HERMES_HOME pointed at a throwaway root "
        "(the flag also neutralises the HERMES_KANBAN_* path pins) before "
        "running this harness."
    )


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------


def parse_pr_refs(
    text: Optional[str], *, default_repo: Optional[str] = None
) -> list[PrRef]:
    """Extract PR references from a block reason, in first-seen order.

    ``default_repo`` resolves bare ``#N`` / ``pull/N`` forms. When it is None
    those forms are DROPPED rather than guessed — an unblock is a real state
    transition and must never rest on an inferred repository.

    ``text``'s OWN qualified refs outrank ``default_repo``. The block reason is
    closer evidence than the card body it was derived from: live card
    ``t_9a74e029`` names ``ANG-Ventures/hermes-home#225`` in plain text, and
    its sibling bare ``#225``/``#228`` were still resolved against
    ``ANG-Ventures/hermes-agent`` — two real PRs in the wrong repository —
    because the BODY carried a qualified hermes-agent ref. A reason that
    contradicts its own sibling numbers is not a repo the gate may act on.

    When the reason names MORE than one distinct repo the bare numbers are
    genuinely ambiguous, so they are dropped entirely rather than attached to
    either — the same fail-safe as disagreeing remotes. Measured over every
    blocked card on all 76 boards: 19 reasons carry bare numbers, 1 also
    carries a qualified ref (``t_9a74e029``, the defect), and 0 name two.

    This is the parse CHOKE POINT — both the locked and unlocked gate paths
    reach bare-``#N`` resolution through here — so the rule cannot be bypassed
    by a caller that assembles its own ``default_repo``.
    """
    if not isinstance(text, str) or not text.strip():
        return []

    refs: list[PrRef] = []
    seen: set[tuple[str, int]] = set()
    found: list[tuple[int, PrRef]] = []

    def add(position: int, repo: Optional[str], raw_number: str) -> None:
        if not repo:
            return
        try:
            number = int(raw_number)
        except (TypeError, ValueError):
            return
        if number <= 0:
            return
        found.append((position, PrRef(repo=repo, number=number)))

    # The reason's own qualified refs override the caller's context for the
    # bare forms below. One distinct repo is an answer; two is ambiguity and
    # resolves to None, which drops the bare numbers.
    own = _corroborated_repos(text)
    if own:
        distinct = {slug.lower(): slug for slug in own}
        default_repo = next(iter(distinct.values())) if len(distinct) == 1 else None

    # Consume the specific forms first, blanking each match so a later, looser
    # pattern cannot re-read the same digits as a different reference. Order is
    # restored by source position afterwards, so the returned list reads in the
    # order a human sees the references in the reason text.
    remaining = text
    for pattern in (_URL_RE, _QUALIFIED_RE):
        out: list[str] = []
        last = 0
        for match in pattern.finditer(remaining):
            add(match.start(), match.group(1), match.group(2))
            out.append(remaining[last:match.start()])
            out.append(" " * (match.end() - match.start()))
            last = match.end()
        out.append(remaining[last:])
        remaining = "".join(out)

    if default_repo:
        for match in _BARE_RE.finditer(remaining):
            add(match.start(), default_repo, match.group(1))

    # Deduplicate only now: a later URL of a PR must not take the place of its earlier shorthand.
    for _, ref in sorted(found, key=lambda pair: pair[0]):
        key = (ref.repo.lower(), ref.number)
        if key not in seen:
            seen.add(key)
            refs.append(ref)
    return refs


def _corroborated_repos(body: str) -> list[str]:
    """Repos named by a PR URL or a qualified ``owner/repo#N`` in the body.

    A slug that is attached to an actual PR reference is evidence, not a
    guess, so it outranks any number of bare mentions.
    """
    out: list[str] = []
    for pattern in (_URL_RE, _QUALIFIED_RE):
        for match in pattern.finditer(body):
            slug = match.group(1)
            if slug not in out:
                out.append(slug)
    return out


# ---------------------------------------------------------------------------
# GitHub lookup
# ---------------------------------------------------------------------------


def query_pr(repo: str, number: int) -> Optional[dict]:
    """Return normalized PR JSON from ``gh api``, or None on ANY failure.

    The normalized shape matches the in-process test seam:
    ``state`` (OPEN/CLOSED/MERGED), ``mergedAt``, ``mergeCommitSha``.
    None is deliberately indistinguishable from "cannot tell" so every caller
    degrades to no-action rather than to a wrong action.
    """
    try:
        proc = subprocess.run(
            ["gh", "api", f"repos/{repo}/pulls/{number}"],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True, encoding="utf-8", errors="replace",
            timeout=_QUERY_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError, TimeoutError):
        return None
    if proc.returncode != 0:
        return None
    try:
        payload = json.loads(proc.stdout or "{}")
    except (TypeError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    merged_at = payload.get("merged_at")
    state = str(payload.get("state") or "").upper()
    return {
        "state": "MERGED" if merged_at else state,
        "mergedAt": merged_at,
        "mergeCommitSha": payload.get("merge_commit_sha"),
    }


# At most this many PRs ride in one ``gh api graphql`` call. 50 aliased
# ``pullRequest`` nodes cost ~1 GraphQL rate-limit point and keep the response
# small; a larger set is split into several calls.
_BATCH_CHUNK = 50
# One batch replaces up to _BATCH_CHUNK five-second REST calls, so it gets a
# proportionally longer (but still bounded) wall budget.
_BATCH_TIMEOUT_SECONDS = _QUERY_TIMEOUT_SECONDS * 3

_PR_NODE_FIELDS = "state mergedAt mergeCommit { oid }"


# GraphQL ``Int`` is a signed 32-bit integer. A literal outside this range makes
# GitHub reject the WHOLE document (``errors``, no ``data``), so such a number
# must never be written into a batch: it cannot name a real PR anyway.
_GQL_INT_MAX = 2**31 - 1

# ``errors`` types that describe the CALL, not one node. Splitting a chunk on
# these would multiply calls into a rate limit / outage, so they stay
# whole-chunk "cannot tell".
_CALL_LEVEL_ERROR_TYPES = frozenset({
    "RATE_LIMITED", "RATE_LIMIT", "SECONDARY_RATE_LIMIT", "FORBIDDEN",
    "INTERNAL", "SERVICE_UNAVAILABLE", "TIMEOUT", "UNAUTHORIZED",
})


def _is_document_rejection(payload) -> bool:
    """True when ``payload`` is errors-only and no error is call-level.

    That is the shape of a document GitHub refused to execute (e.g. a literal
    one node made invalid). Splitting the chunk isolates the bad node so it
    cannot blind its neighbours.
    """
    if not isinstance(payload, dict) or payload.get("data"):
        return False
    errors = payload.get("errors")
    if not isinstance(errors, list) or not errors:
        return False
    for err in errors:
        if not isinstance(err, dict):
            return False
        etype = str(err.get("type") or "").upper()
        message = str(err.get("message") or "").lower()
        if etype in _CALL_LEVEL_ERROR_TYPES or "rate limit" in message:
            return False
    return True


def _query_pr_chunk(repo: str, numbers: list[int]) -> dict[int, Optional[dict]]:
    """One ``gh api graphql`` call for ``numbers`` (<= _BATCH_CHUNK) in ``repo``.

    Every number maps to the :func:`query_pr` shape or None. A failed call
    (spawn error, timeout, unparseable output, no ``data``) is None for the
    whole chunk. ``gh`` exits 1 when ANY node errors (a deleted/unknown PR is a
    ``NOT_FOUND`` entry in ``errors``) while still printing the resolved nodes,
    so the exit code alone is not treated as fatal: whatever ``data`` carries
    is used and the rest are None. Otherwise one missing PR would blind the
    gate to its 49 neighbours on every tick.
    """
    out: dict[int, Optional[dict]] = {n: None for n in numbers}
    owner, _, name = repo.partition("/")
    if not owner or not name or not numbers:
        return out
    aliases = " ".join(
        f"p{n}: pullRequest(number: {int(n)}) {{ {_PR_NODE_FIELDS} }}"
        for n in numbers
    )
    query = (
        "query($owner: String!, $name: String!) { "
        f"repository(owner: $owner, name: $name) {{ {aliases} }} }}"
    )
    try:
        proc = subprocess.run(
            ["gh", "api", "graphql",
             "-f", f"owner={owner}", "-f", f"name={name}",
             "-f", f"query={query}"],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True, encoding="utf-8", errors="replace",
            timeout=_BATCH_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError, TimeoutError):
        return out
    try:
        payload = json.loads(proc.stdout or "")
    except (TypeError, ValueError):
        return out
    data = payload.get("data") if isinstance(payload, dict) else None
    repository = data.get("repository") if isinstance(data, dict) else None
    if not isinstance(repository, dict):
        if len(numbers) > 1 and _is_document_rejection(payload):
            # GitHub refused the whole document (no data at all). Bisect so a
            # single bad node costs O(log n) extra calls instead of blinding
            # every neighbour on every tick. Results keep the same contract:
            # anything still unresolved stays None.
            mid = len(numbers) // 2
            out.update(_query_pr_chunk(repo, numbers[:mid]))
            out.update(_query_pr_chunk(repo, numbers[mid:]))
        return out
    for n in numbers:
        node = repository.get(f"p{n}")
        if not isinstance(node, dict):
            continue
        merged_at = node.get("mergedAt")
        state = str(node.get("state") or "").upper()
        commit = node.get("mergeCommit")
        sha = commit.get("oid") if isinstance(commit, dict) else None
        out[n] = {
            "state": "MERGED" if merged_at else state,
            "mergedAt": merged_at,
            "mergeCommitSha": sha,
        }
    return out


def query_prs(repo: str, numbers: Iterable[int]) -> dict[int, Optional[dict]]:
    """Batched :func:`query_pr`: one ``gh api graphql`` call per 50 PRs.

    Same normalized shape and the same "None means cannot tell" contract,
    per number. Used by the dispatcher prefetch so a tick forks one ``gh``
    per repo instead of one per open PR.
    """
    ordered = list(dict.fromkeys(int(n) for n in numbers))
    # A number outside GraphQL's Int range would make GitHub reject the whole
    # chunk; it can never name a real PR, so it is None exactly like NOT_FOUND
    # and never enters a batch.
    out: dict[int, Optional[dict]] = {
        n: None for n in ordered if not 1 <= n <= _GQL_INT_MAX
    }
    ordered = [n for n in ordered if 1 <= n <= _GQL_INT_MAX]
    for i in range(0, len(ordered), _BATCH_CHUNK):
        out.update(_query_pr_chunk(repo, ordered[i:i + _BATCH_CHUNK]))
    return out


def _merge_sha(payload: dict) -> Optional[str]:
    commit = payload.get("mergeCommit")
    if isinstance(commit, dict):
        oid = commit.get("oid") or commit.get("sha")
        if oid:
            return str(oid)
    for key in ("mergeCommitSha", "mergeCommitOid"):
        if payload.get(key):
            return str(payload[key])
    return None


def _prune_cache() -> None:
    while len(_CACHE) > _CACHE_LIMIT:
        _CACHE.pop(next(iter(_CACHE)))


# The genuine ``gh``-backed oracle, captured at import. ``assert_write_allowed``
# compares against THIS, never against the module attribute: a harness that
# monkeypatches ``kanban_pr_gate.query_pr`` would otherwise rebind the very name
# the guard checks and vouch for its own stub. That is exactly how the
# 2026-09-21 probe fabricated 20 gate_auto_resolved events.
_REAL_QUERY_PR = query_pr
# Same capture for the batched oracle the prefetch reaches via the module
# attribute: a rebound ``kanban_pr_gate.query_prs`` must not vouch for itself.
_REAL_QUERY_PRS = query_prs


# ---------------------------------------------------------------------------
# Deploy premise: MERGED is not LIVE
# ---------------------------------------------------------------------------


def names_deploy_tree(*texts: Optional[str]) -> bool:
    """True when any of ``texts`` names a deploy tree (``~/.hermes`` family)."""
    return any(
        isinstance(text, str) and _DEPLOY_TREE_MENTION_RE.search(text)
        for text in texts
    )


def names_deploy_gate(reason: Optional[str]) -> bool:
    """True when a block reason states its gate is a DEPLOY, not a merge."""
    if not isinstance(reason, str):
        return False
    return bool(_DEPLOY_WORD_RE.search(_NO_DEPLOY_RE.sub(" ", reason)))


def owner_holds_unblock(reason: Optional[str]) -> bool:
    """True when a block reason reserves the unblock for a named owner."""
    return isinstance(reason, str) and bool(_OWNER_HELD_RE.search(reason))


def deploy_tree_for(repo: str) -> Optional[str]:
    """The ``~``-relative deploy tree for ``repo``, or None (merge-only repo)."""
    return DEPLOY_TREES.get(repo.lower()) if isinstance(repo, str) else None


def is_deployed(tree: str, sha: str) -> bool:
    """True only when ``sha`` is an ancestor of ``tree``'s HEAD.

    ``git -C <tree> merge-base --is-ancestor <sha> HEAD``: rc 0 is the only
    success. rc 1 (not an ancestor), rc 128 (object unknown — the tree has not
    even fetched it), a missing tree, or a timeout all answer False: a card is
    never resumed on a deploy that cannot be proven.
    """
    if not tree or not sha:
        return False
    path = os.path.expanduser(tree)
    try:
        proc = subprocess.run(
            ["git", "-C", path, "merge-base", "--is-ancestor", sha, "HEAD"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=_QUERY_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError, TimeoutError):
        return False
    return proc.returncode == 0


_REAL_IS_DEPLOYED = is_deployed


def _deploy_checks(
    refs: Iterable[PrRef], *, reason: Optional[str], body: Optional[str],
) -> list[tuple[PrRef, Optional[str]]]:
    """``(ref, tree)`` pairs whose merge must ALSO be live before unblocking.

    Empty unless the card's reason or body names a deploy tree, or the reason
    states a deploy gate. Then one pair per ref whose repo maps to a tree.
    When the REASON states a deploy gate, an unmapped ref is included with
    ``tree=None``: its deploy cannot be proven, so it holds. A tree mention
    alone keeps unmapped repos merge-only (the pre-t_a7287385 behaviour).
    """
    stated = names_deploy_gate(reason)
    if not stated and not names_deploy_tree(reason, body):
        return []
    out: list[tuple[PrRef, Optional[str]]] = []
    for ref in refs:
        tree = deploy_tree_for(ref.repo)
        if tree or stated:
            out.append((ref, tree))
    return out


def _deploy_marker(pending: Iterable[tuple[str, Optional[str]]]) -> str:
    names = sorted({f"{tree}@{sha or 'unknown'}" for tree, sha in pending})
    return "<!-- gate-deploy:" + "|".join(names) + " -->"


_UNVERIFIABLE_TREE = "<no deploy tree>"


def _awaiting_deploy_sentence(
    pending: list[tuple[PrRef, "_CacheEntry", Optional[str]]],
) -> str:
    parts = [
        f"{ref} MERGED, awaiting deploy of {(entry.sha or 'unknown')[:8]} "
        + (f"into {tree}" if tree else "(unverifiable: no deploy tree for this repo)")
        for ref, entry, tree in pending
    ]
    marker = _deploy_marker(
        (tree or _UNVERIFIABLE_TREE, entry.sha) for _, entry, tree in pending
    )
    tail = (
        " A merge in a repo with no mapped deploy tree cannot be proven live, "
        "so this gate will NOT auto-resolve: unblock it by hand once deployed."
        if any(tree is None for _, _, tree in pending) else ""
    )
    return (
        "gate held: " + "; ".join(parts) + ". The card's premise is the "
        "change being LIVE, so it stays blocked until the merge commit is an "
        f"ancestor of the tree's HEAD.{tail}\n{marker}"
    )


class _Resolver:
    """Bounded, cached PR-state resolution for one tick."""

    def __init__(
        self,
        *,
        query_fn: Callable[[str, int], Optional[dict]],
        max_lookups: int,
        now: float,
        prefetched: Optional[_PrefetchResult] = None,
    ) -> None:
        self._query_fn = query_fn
        self._remaining = max_lookups
        self._now = now
        self._prefetched = prefetched
        # Includes failures. A failed unique PR lookup is attempted once in this
        # tick, but remains retryable on the next tick because it never enters
        # the process-lifetime cache.
        self._attempted: dict[tuple[str, int], Optional[_CacheEntry]] = {}
        # Cause text for the keys that failed this tick, surfaced in the single
        # warning the caller emits per failed unique PR.
        self.failure_causes: dict[tuple[str, int], str] = {}
        self.budget_exhausted = False

    def resolve(self, ref: PrRef) -> Optional[_CacheEntry]:
        """Return the cached/fresh state, or None when it cannot be determined."""
        key = (ref.repo.lower(), ref.number)
        if key in self._attempted:
            return self._attempted[key]
        entry = _CACHE.get(key)
        if entry is not None and (
            entry.terminal or self._now - entry.fetched_at < CACHE_TTL_SECONDS
        ):
            self._attempted[key] = entry
            return entry

        if self._prefetched is not None:
            if key in self._prefetched.capped:
                self.budget_exhausted = True
                self._attempted[key] = None
                return None
            # A missing key means the card's block changed after the unlocked
            # snapshot. Never perform replacement network I/O under the lock.
            payload = self._prefetched.payloads.get(key)
            cause = self._prefetched.errors.get(key)
            if cause:
                self.failure_causes[key] = cause
        else:
            if self._remaining <= 0:
                self.budget_exhausted = True
                self._attempted[key] = None
                return None
            self._remaining -= 1
            try:
                payload = self._query_fn(ref.repo, ref.number)
            except Exception as exc:  # defensive provider seam
                # Same failure class as a None return: no action, and the
                # caller emits the one permitted warning.
                self.failure_causes[key] = f"{type(exc).__name__}: {exc}"
                payload = None

        if payload is None:
            self._attempted[key] = None
            return None
        merged_at = payload.get("mergedAt")
        state = "MERGED" if merged_at else str(payload.get("state") or "").upper()
        if state not in {"OPEN", "CLOSED", "MERGED"}:
            self._attempted[key] = None
            return None
        entry = _CacheEntry(
            state=state,
            sha=_merge_sha(payload),
            merged_at=str(merged_at) if merged_at else None,
            fetched_at=self._now,
            terminal=state == "MERGED",
        )
        _CACHE[key] = entry
        _prune_cache()
        self._attempted[key] = entry
        return entry


# ---------------------------------------------------------------------------
# Board reads
# ---------------------------------------------------------------------------


def _closed_ref_marker(refs: Iterable[PrRef]) -> str:
    names = sorted({str(ref).lower() for ref in refs})
    return "<!-- gate-pr-set:" + "|".join(names) + " -->"


def _has_comment_marker(
    conn: sqlite3.Connection, task_id: str, marker: str,
) -> bool:
    row = conn.execute(
        "SELECT 1 FROM task_comments "
        "WHERE task_id = ? AND instr(body, ?) > 0 LIMIT 1",
        (task_id, marker),
    ).fetchone()
    return row is not None


def _already_flagged_closed(
    conn: sqlite3.Connection, task_id: str, refs: Iterable[PrRef]
) -> bool:
    """True when the closed-unmerged advisory was already posted for these PRs.

    Without this the advisory would be re-posted on every 60-second tick, which
    is the exact "automation spams the card" failure mode the board already has
    enough of. The marker includes the PR set so a later re-block on a different
    closed PR still gets the required human advisory.
    """
    marker = _closed_ref_marker(refs)
    row = conn.execute(
        "SELECT 1 FROM task_comments "
        "WHERE task_id = ? AND instr(body, ?) > 0 LIMIT 1",
        (task_id, marker),
    ).fetchone()
    return row is not None


_CLOSED_MARKER = "gate object closed without merge"
_SATISFIED_PREFIX = "gate satisfied"
_AUTHOR = "kanban-pr-gate"


def _satisfied_sentence(entries: list[tuple[PrRef, _CacheEntry]]) -> str:
    parts = []
    for ref, entry in entries:
        sha8 = (entry.sha or "")[:8] or "unknown"
        when = entry.merged_at or "unknown"
        parts.append(f"{ref} merged {sha8} at {when}")
    return f"{_SATISFIED_PREFIX}: " + "; ".join(parts)


def _closed_sentence(entries: list[tuple[PrRef, _CacheEntry]]) -> str:
    refs = [ref for ref, _ in entries]
    names = ", ".join(str(ref) for ref in refs)
    return (
        f"{_CLOSED_MARKER}: {names} — needs a human. "
        "The card stays blocked; re-point it at the live PR or unblock it "
        f"explicitly once the work has landed some other way.\n{_closed_ref_marker(refs)}"
    )


_PREFETCH_WORKERS = 6
# Wall budget for one tick's deploy-ancestry probes (FleetReview #32). A probe
# past it is not run; the locked pass reads the missing answer as
# "unverified" and holds the card for the next tick.
_PREFETCH_DEPLOY_BUDGET_S = 30.0
# (tree, sha) pairs the last tick ran out of budget before probing. The next
# tick probes them FIRST, so a slow early probe cannot starve later refs on
# every tick: each tick answers at least one pair, oldest-starved first.
_DEPLOY_PROBE_STARVED: list[tuple[str, str]] = []




def _prefetch_refs(conn, contexts, deploy_checks):
    for tid, (rows, refs) in waits.pr_cards(conn).items():
        contexts[tid] = (rows, None)
        for row in rows:
            if row.id in refs and row.kind == 'pr_deployed':
                ref = refs[row.id]
                deploy_checks.append((ref, deploy_tree_for(ref.repo)))
        yield from refs.values()


def prefetch_pr_gate_states(
    conn: sqlite3.Connection,
    *,
    query_fn: Optional[Callable[[str, int], Optional[dict]]] = None,
    max_lookups: int = MAX_LOOKUPS_PER_TICK,
    now: Optional[float] = None,
    deploy_fn: Optional[Callable[[str, str], bool]] = None,
) -> _PrefetchResult:
    """Fetch stale PR states concurrently before the dispatch writer lock.

    The returned snapshot is reapplied only after the card's open waits are read
    again under the lock. A changed or new wait is absent from the snapshot and
    therefore causes a fail-safe no-op, never lock-held I/O.
    Six workers bound 30 five-second lookups to roughly 25 seconds worst case.
    """
    query_fn = query_fn or query_pr
    deploy_fn = deploy_fn or is_deployed
    now = time.time() if now is None else now
    # Same harness-safety gate as the locked pass: refuse a fabricated oracle
    # aimed at a live board at the FIRST entry point of the tick.
    assert_write_allowed(query_fn, deploy_fn=deploy_fn)
    unique: dict[tuple[str, int], PrRef] = {}
    contexts: dict[str, tuple[tuple, Optional[str]]] = {}
    deploy_checks: list[tuple[PrRef, Optional[str]]] = []
    for ref in _prefetch_refs(conn, contexts, deploy_checks):
        key = (ref.repo.lower(), ref.number)
        entry = _CACHE.get(key)
        if entry is not None and (entry.terminal or now - entry.fetched_at < CACHE_TTL_SECONDS):
            continue
        unique.setdefault(key, ref)

    keys = list(unique)
    selected = keys[:max(0, max_lookups)]
    capped = frozenset(keys[len(selected):])
    payloads: dict[tuple[str, int], Optional[dict]] = {}
    errors: dict[tuple[str, int], str] = {}
    if not selected:
        return _PrefetchResult(
            payloads=payloads, capped=capped, now=now, errors=errors,
            contexts=contexts,
            deployed=_prefetch_deploys(deploy_checks, payloads, deploy_fn),
        )

    if query_fn is _REAL_QUERY_PR:
        # Production oracle: one ``gh api graphql`` per repo per 50 PRs rather
        # than one forked ``gh`` per PR (py-spy, Apollo 2026-10-26: the per-PR
        # fork was 9.6 % of all gateway samples). An injected/monkeypatched
        # query function is a test seam and keeps the per-PR path below.
        by_repo: dict[str, list[tuple[str, int]]] = {}
        for key in selected:
            by_repo.setdefault(key[0], []).append(key)
        jobs = [
            (unique[keys_[0]].repo, keys_[i:i + _BATCH_CHUNK])
            for keys_ in by_repo.values()
            for i in range(0, len(keys_), _BATCH_CHUNK)
        ]
        workers = min(_PREFETCH_WORKERS, len(jobs))
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {
                pool.submit(query_prs, repo, [k[1] for k in chunk]): chunk
                for repo, chunk in jobs
            }
            for future in concurrent.futures.as_completed(futures):
                chunk = futures[future]
                try:
                    answers = future.result()
                except Exception as exc:  # defensive: same as a raised lookup
                    answers = {}
                    for key in chunk:
                        errors[key] = f"{type(exc).__name__}: {exc}"
                for key in chunk:
                    payloads[key] = answers.get(key[1])
        return _PrefetchResult(
            payloads=payloads, capped=capped, now=now, errors=errors,
            contexts=contexts,
            deployed=_prefetch_deploys(deploy_checks, payloads, deploy_fn),
        )

    workers = min(_PREFETCH_WORKERS, len(selected))
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {
            pool.submit(query_fn, unique[key].repo, unique[key].number): key
            for key in selected
        }
        for future in concurrent.futures.as_completed(futures):
            key = futures[future]
            try:
                payloads[key] = future.result()
            except Exception as exc:  # defensive provider seam
                # Deliberately NOT logged here: a raised lookup and a None
                # lookup are the same failure, and the contract allows ONE
                # warning per failed unique PR per tick. The cause travels to
                # reevaluate_pr_gates(), which owns that single warning.
                payloads[key] = None
                errors[key] = f"{type(exc).__name__}: {exc}"
    return _PrefetchResult(
        payloads=payloads, capped=capped, now=now, errors=errors,
        contexts=contexts,
        deployed=_prefetch_deploys(deploy_checks, payloads, deploy_fn),
    )


def _prefetch_deploys(
    checks: list[tuple[PrRef, Optional[str]]],
    payloads: dict[tuple[str, int], Optional[dict]],
    deploy_fn: Callable[[str, str], bool],
) -> dict[tuple[str, str], bool]:
    """Answer every deploy-ancestry question the locked pass can ask.

    The merge SHA comes from this tick's payload or the permanent MERGED cache
    — the same two sources :class:`_Resolver` will read under the lock — so
    every key the locked pass looks up is present here. Unmerged or
    SHA-less refs are skipped: they cannot be deployed yet.
    """
    pending: list[tuple[str, str]] = []
    for ref, tree in checks:
        if tree is None:
            continue  # unmapped repo: no tree to probe; the locked pass holds it
        key = (ref.repo.lower(), ref.number)
        sha: Optional[str] = None
        payload = payloads.get(key)
        if isinstance(payload, dict):
            if payload.get("mergedAt") or str(payload.get("state") or "").upper() == "MERGED":
                sha = _merge_sha(payload)
        else:
            entry = _CACHE.get(key)
            if entry is not None and entry.state == "MERGED":
                sha = entry.sha
        if sha and (tree, sha) not in pending:
            pending.append((tree, sha))
    # Last tick's starved pairs go first (still-wanted ones only), then the rest.
    wanted = set(pending)
    starved = [pair for pair in _DEPLOY_PROBE_STARVED if pair in wanted]
    order = starved + [pair for pair in pending if pair not in set(starved)]
    out: dict[tuple[str, str], bool] = {}
    deadline = time.monotonic() + _PREFETCH_DEPLOY_BUDGET_S
    for i, (tree, sha) in enumerate(order):
        if out and time.monotonic() >= deadline:
            # budget spent: the rest stay unanswered (unverified) this tick
            # and are probed first next tick.
            _DEPLOY_PROBE_STARVED[:] = order[i:]
            return out
        try:
            out[(tree, sha)] = bool(deploy_fn(tree, sha))
        except Exception:  # defensive seam: unprovable deploy = not deployed
            out[(tree, sha)] = False
    _DEPLOY_PROBE_STARVED.clear()
    return out


# ---------------------------------------------------------------------------
# The tick pass
# ---------------------------------------------------------------------------


def _deployment(tree, sha, prefetched, deploy_fn):
    if not tree or not sha:
        return False
    if prefetched is not None:
        return prefetched.deployed.get((tree, sha))
    try:
        return bool(deploy_fn(tree, sha))
    except Exception:
        logging.getLogger(__name__).exception("kanban PR-gate: deploy probe failed")
        return False


def reevaluate_pr_gates(
    conn: sqlite3.Connection,
    *,
    query_fn: Optional[Callable[[str, int], Optional[dict]]] = None,
    max_lookups: int = MAX_LOOKUPS_PER_TICK,
    now: Optional[float] = None,
    prefetched: Optional[_PrefetchResult] = None,
    deploy_fn: Optional[Callable[[str, str], bool]] = None,
) -> list[GateOutcome]:
    """Re-evaluate every parked card that has an automatic PR wait.

    Return one GateOutcome per candidate.

    Safe to call on every dispatcher tick: bounded lookups, cached results, and
    every uncertain path degrades to no action.
    """
    query_fn = query_fn or query_pr
    deploy_fn = deploy_fn or is_deployed
    if prefetched is not None:
        now = prefetched.now
    now = time.time() if now is None else now
    # Harness safety gate, BEFORE any card is read or mutated: a stubbed oracle
    # aimed at a live board is refused outright rather than allowed to write a
    # fabricated gate_auto_resolved. See the module docstring.
    assert_write_allowed(query_fn, deploy_fn=deploy_fn)
    resolver = _Resolver(
        query_fn=query_fn,
        max_lookups=max_lookups,
        now=now,
        prefetched=prefetched,
    )

    cards = waits.pr_cards(conn, None if prefetched is None else prefetched.contexts)
    warned = set()
    return [waits.pr_outcome(conn, tid, rows, refs, resolver, prefetched, deploy_fn, warned)
            for tid, (rows, refs) in cards.items()]


def _safe_comment(conn: sqlite3.Connection, task_id: str, body: str) -> None:
    """Post a board comment; a comment failure must never abort the tick."""
    try:
        from hermes_cli import kanban_db as kb

        kb.add_comment(conn, task_id, _AUTHOR, body)
    except Exception as exc:  # pragma: no cover - defensive
        _log.warning(
            "kanban PR-gate: could not comment on %s: %s", task_id, exc,
        )


def _apply_satisfied(
    conn: sqlite3.Connection,
    task_id: str,
    names: tuple[str, ...],
    detail: str,
) -> GateOutcome:
    """Unblock a card whose every referenced PR has merged."""
    from hermes_cli import kanban_db as kb

    try:
        unblocked = kb.unblock_task(conn, task_id)
    except Exception as exc:  # pragma: no cover - defensive
        _log.warning(
            "kanban PR-gate: unblock of %s failed: %s", task_id, exc,
        )
        return GateOutcome(
            task_id=task_id, action="lookup_failed", prs=names,
            detail=f"unblock failed: {exc}",
        )
    if not unblocked:
        # Raced with a concurrent writer; the next tick re-evaluates.
        return GateOutcome(
            task_id=task_id, action="held", prs=names,
            detail="card left the blocked state before the unblock landed",
        )
    _safe_comment(conn, task_id, detail)
    with kb.write_txn(conn, allow_nested=True):
        kb._append_event(
            conn, task_id, "gate_auto_resolved",
            {"prs": list(names), "detail": detail},
        )
    _log.info("kanban PR-gate: %s auto-resolved — %s", task_id, detail)
    return GateOutcome(
        task_id=task_id, action="unblocked", prs=names, detail=detail,
    )
