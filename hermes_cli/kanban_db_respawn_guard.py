"""Respawn guard: the per-card decision whether a ready/review task may be
re-spawned on this tick.

Split out of ``hermes_cli.kanban_db_dispatch``; origin-resident helpers are
reached late-bound via ``_kb`` (import-cycle breaking) so monkeypatching
``kanban_db.<name>`` keeps working. ``kanban_db_dispatch`` re-imports
:func:`check_respawn_guard` at the bottom of the module — callers and tests
keep reading/patching ``kanban_db_dispatch.check_respawn_guard``.
"""

from __future__ import annotations

import logging
import re
import sqlite3
import time
from typing import TYPE_CHECKING
from typing import Any
from typing import Iterator
from typing import Optional

from hermes_cli import kanban_loop_host as _klh

_log = logging.getLogger(__name__)

if TYPE_CHECKING:
    from hermes_cli.kanban_db import _PrStateResolver

# Patterns in a failed run's recorded error that indicate a quota / auth
# blocker. These errors won't resolve by retrying immediately — auto-block
# instead. The auth family is a curated list, not an open `auth\w*` stem: that
# stem also matched ordinary English words like "author"/"authored"/
# "authoring"/"authoritative" in worker progress prose, parking a healthy card
# forever (#117009).
_RESPAWN_BLOCKER_RE = re.compile(
    r"\b(quota|rate[\s_\-]?limit|429|403|"
    r"auth|authenticat(?:e|es|ed|ing|ion)|authoriz(?:e|es|ed|ing|ation)|"
    r"authoris(?:e|es|ed|ing|ation)|authz|"
    r"unauthorized|forbidden|billing|subscription|"
    r"access[\s_]denied|permission[\s_]denied|"
    r"invalid[\s_]api[\s_]key)\b",
    re.IGNORECASE,
)

# Within this window a completed run counts as "recent proof"; don't re-spawn.
_RESPAWN_GUARD_SUCCESS_WINDOW = 3600  # 1 hour

# Within this window a GitHub PR URL in a comment blocks re-spawn.
_RESPAWN_GUARD_PR_WINDOW = 86400  # 24 hours

_RESPAWN_GUARD_PR_URL_RE = re.compile(
    r"https?://github\.com/[^/\s]+/[^/\s]+/pull/[^\s]+",
    re.IGNORECASE,
)


def _ledger_pr_owner_stale_skips(
    conn: sqlite3.Connection, task_id: str, owners: list,
) -> None:
    """Record ``pr_owner_stale_skipped`` on each owner a heartbeat kept fresh (t_0a9a20ea).

    Once per owner run: the guard runs every tick, and the event is for the
    operator reading ``kanban tail`` after the fact, not a heartbeat mirror.

    A dry-run preview decides on a ``query_only`` connection (t_31b96b29): it keeps the
    guard's verdict and skips this audit write; the next live tick records it.
    """
    from . import kanban_pr_owner as _kpo

    if not owners or conn.execute("PRAGMA query_only").fetchone()[0]:
        return
    for owner in owners:
        if owner.get("stale_skipped") != _kpo.STALE_SKIP_REASON:
            continue
        run_id = owner.get("run_id")
        already = conn.execute(
            "SELECT 1 FROM task_events WHERE task_id = ? AND kind = ? "
            "AND run_id IS ? LIMIT 1",
            (owner["task_id"], _kpo.STALE_SKIP_EVENT, run_id),
        ).fetchone()
        if already is not None:
            continue
        with _kbc.write_txn(conn):
            _kb._append_event(
                conn, owner["task_id"], _kpo.STALE_SKIP_EVENT,
                {"reason": _kpo.STALE_SKIP_REASON, "pr": owner["pr"],
                 "waiting": task_id, "last_progress_at": owner.get("last_heartbeat_at"),
                 "head_committed_at": owner.get("head_committed_at")},
                run_id=run_id,
            )


_HANDED_ON = "AND kind IN ('assigned', 'changes_requested', 'sendback', 'review_reopened')"
# With the rows on, a killed run's PR is the card's without a hand-back. Refused one, the card works on.
_HANDED_ON_ROWS = _HANDED_ON[:-1] + ", 'timed_out_handback_refused')"


def check_respawn_guard(
    conn: sqlite3.Connection,
    task_id: str,
    *,
    lane: str = "ready",
    pr_state_resolver: Optional[_PrStateResolver] = None,
    detail: Optional[dict] = None,
) -> Optional[str]:
    """Return a guard reason if ``task_id`` should NOT be re-spawned, else None.

    Called per ready/review task in ``dispatch_once`` before any claim attempt.
    Returning a reason defers the spawn this tick; the task stays in its
    source phase and gets another chance on the next dispatcher tick.

    ``detail`` (optional dict) is filled in-place for the failure-derived
    reasons (``rate_limit_cooldown`` / ``blocker_auth``) with ``error`` (the
    stamped text), ``recorded_at`` (when the failing run ended) and
    ``eligible_at`` (when the guard stops deferring), so the dispatcher can
    name WHICH error is holding the task and HOW OLD it is.

    ``lane`` names the dispatch column the task is being spawned from
    (``"ready"`` or ``"review"``). In the review lane the
    ``recent_success`` and ``active_pr`` rules are skipped: a recent PR
    URL comment (and often a recent completed run) is the *precondition*
    of the canonical review handoff — a worker opened a PR and requested
    review — not a duplicate-work signal. Rate-limit cooldown and the
    auth-blocker check still apply in every lane.

    Checks in priority order:

    ``"infrastructure_cooldown"``
        The latest run is a ``spawn_failed`` the host refused (no restart-safe
        scope, #114720) within the rate-limit cooldown. Never counted.

    ``"rate_limit_cooldown"``
        The task's most recent run ended with the ``rate_limited`` outcome
        (a worker bailed on a provider quota wall via the EX_TEMPFAIL
        sentinel) within ``_resolve_rate_limit_cooldown_seconds()``. The
        quota almost certainly hasn't reset yet, so defer the respawn until
        the cooldown elapses — then allow a cheap probe. This is checked
        BEFORE ``blocker_auth`` because the rate-limit requeue stamps a
        quota-flavored ``last_failure_error`` that would otherwise match the
        auth-blocker regex and park the task forever (the rate-limit path
        never increments ``consecutive_failures``, so the breaker can't free
        it). Once the cooldown elapses the task falls through and respawns.

    ``"blocker_auth"``
        The latest run's error (``_blocker_evidence``) matches a quota /
        authentication pattern while the task's ``last_failure_error`` stamp
        still stands. Retrying immediately is unlikely to help (rate limits
        reset on a timer; auth needs human action), so we defer to the
        next tick. The existing ``consecutive_failures`` counter still
        trips the auto-block circuit breaker after ``failure_limit``
        consecutive failures, so a persistent auth error eventually
        blocks via the normal path — but a transient 429 gets a few
        ticks of recovery first.

    ``"recent_success"``
        A completed run exists within ``_RESPAWN_GUARD_SUCCESS_WINDOW``
        seconds. Useful work already succeeded for this task; wait for an
        explicit re-queue rather than immediately re-spawning. Bypassed when an
        explicit re-queue event (status change, promote, unblock, reclaim)
        arrives AFTER that completion — that's a deliberate re-run request.

    ``"active_pr"``
        A GitHub PR URL appears in a recent task comment (within
        ``_RESPAWN_GUARD_PR_WINDOW`` seconds).  A prior worker already
        opened a PR; re-spawning risks a duplicate PR on the same task.
        A PR whose head branch names a DIFFERENT card id is skipped (see
        ``_pr_belongs_to_other_card``). An OPEN PR only the card's worker can
        move (mergeStateStatus DIRTY/BEHIND/UNSTABLE or a red check, see
        ``_pr_needs_its_worker``) holds the card ONLY while a prior worker is
        alive; a workerless card spawns so its worker can fix the PR.
        ``detail`` gets ``pr``, ``pr_state``, ``merge_state`` and ``hold``
        (``worker alive`` / ``PR mergeable, closer will land it`` /
        ``PR merge state unknown``) for the PR that is holding the card.

    Stale / dead claim locks are NOT a guard reason — they are handled
    by ``release_stale_claims`` and ``detect_crashed_workers`` which
    reset the task to ``ready`` only after verifying the lock is
    genuinely dead (no live PID on this host).
    """
    from . import kanban_db_waits as waits

    row = conn.execute(
        "SELECT last_failure_error, next_eligible_at FROM tasks WHERE id = ?",
        (task_id,),
    ).fetchone()
    if row is None:
        return None

    now = int(time.time())
    reason, rows, writable = _spawn_check(conn, task_id, lane, detail, now)

    def finish(reason, **hold):
        # Dispatch resolves stale ownership after this check. Keep the same wait
        # until the reassignment or refusal event records its final decision.
        if writable and not (reason is None and detail and detail.get("pr_owner_stale")):
            try:
                waits.sync_spawn(conn, task_id, rows, hold)
            except (sqlite3.Error, ValueError) as exc:
                _log.warning("spawn wait update failed for %s: %s", task_id, exc)
                if waits.mode() == "on":
                    return "waits_unreadable"
        return reason

    if reason:
        return finish(reason)

    # 0b. One running card per PR (t_cb70d390). A fresh owner holds the card;
    #     a stale one (run, heartbeat and PR head all >2 h old) is left in
    #     ``detail["pr_owner_stale"]`` for the dispatcher to reclaim.
    if lane == "ready":
        from . import kanban_pr_owner as _kpo

        owners = _kpo.spawn_owners(conn, task_id, now=now)
        fresh = [o for o in owners if not o["stale"]]
        _ledger_pr_owner_stale_skips(conn, task_id, fresh)
        if fresh:
            if detail is not None:
                detail.update(
                    pr=fresh[0]["pr"], owner=fresh[0]["task_id"],
                    pr_owner=fresh[0]["pr_owner"], hold=_kpo.describe(fresh[0]),
                )
            return finish(_kpo.GUARD_REASON, kind="pr_owner", target=fresh[0]["task_id"])
        if owners:
            if detail is None:
                # No out-param means nobody can reclaim the stale owner:
                # hold rather than spawn a second writer beside it.
                return finish(_kpo.GUARD_REASON, kind="pr_owner", target=owners[0]["task_id"])
            detail["pr_owner_stale"] = owners

    # 1. Rate-limit cooldown. The most recent run ended ``rate_limited``
    #    (quota wall) — defer while inside the cooldown window, then allow a
    #    cheap probe. Must run BEFORE the blocker_auth regex check, because a
    #    rate-limit requeue stamps a quota-flavored last_failure_error that
    #    the regex would otherwise match → defer forever (no failure counter
    #    increment on this path means the breaker can never free it).
    #
    #    We look at the LATEST run only (ORDER BY ended_at DESC LIMIT 1): if a
    #    newer crash/completion superseded the rate-limit run, this guard
    #    no longer applies and the normal paths take over.
    #
    #    A requeue / lane-change event (``_RESPAWN_GUARD_FAILURE_RESET_KINDS``)
    #    at/after the rate-limited run resets the cooldown: the wall belonged
    #    to the provider lane the task was on when it hit it.
    rl_cooldown = _kb._resolve_rate_limit_cooldown_seconds()
    latest_run = conn.execute(
        "SELECT id, outcome, ended_at, error, metadata FROM task_runs "
        "WHERE task_id = ? AND ended_at IS NOT NULL "
        "ORDER BY ended_at DESC, id DESC LIMIT 1",  # runs end on whole seconds: the later insert wins a tie
        (task_id,),
    ).fetchone()
    latest_outcome = latest_run["outcome"] if latest_run is not None else None
    failed_at: Optional[int] = _kb._to_epoch(latest_run["ended_at"]) if latest_run is not None else None
    # An infrastructure spawn refusal (#114720) shares the cooldown: the host
    # condition is not the card's, so it retries forever, spaced, and never
    # reaches the breaker.
    host_spill = infrastructure = False
    if latest_outcome == "spawn_failed":
        _meta = _kb._json_dict(latest_run["metadata"])
        # A pool host could not create the workspace (t_9fb4d477) or could
        # not be reached at all (t_62763de9): the planner already skips
        # that (host, board) pair / host, so the card may spill on the very
        # next tick (no infrastructure cooldown). Its "Permission denied"
        # text is a host fact, never an auth blocker on the card. The
        # success / active-PR guards below still apply (Prism 91b0b2efe4c1).
        host_spill = bool(_meta.get("board_fault") or _meta.get("host_unreachable"))
        infrastructure = bool(_meta.get("infrastructure"))
        if rl_cooldown > 0 and infrastructure and not host_spill:
            if failed_at is not None and (now - failed_at) < rl_cooldown:
                if detail is not None:
                    detail.update(recorded_at=failed_at, eligible_at=failed_at + rl_cooldown)
                return finish("infrastructure_cooldown", kind="cooldown", target=str(latest_run["id"]),
                              run_id=latest_run["id"], due_at=failed_at + rl_cooldown)
    if latest_outcome in ("rate_limited", "infra_unavailable"):
        if failed_at is not None and _kb._respawn_guard_failure_reset_after(
            conn, task_id, failed_at,
        ):
            return finish(None)
        eligible_at = _kb._respawn_guard_eligible_at(
            row["next_eligible_at"], failed_at, rl_cooldown,
        )
        streak = 0
        if latest_outcome == "rate_limited" and failed_at is not None:
            # Escalate by the consecutive streak (5m/15m/45m/2h). Computed
            # here, not only at release, so rows stamped before this ladder
            # existed and any other release path are held too.
            streak = _kb.consecutive_rate_limited_runs(conn, task_id)
            laddered = failed_at + _kb._rate_limit_hold_seconds(streak, base=rl_cooldown)
            eligible_at = laddered if eligible_at is None else max(int(eligible_at), laddered)
        if eligible_at is not None and now < int(eligible_at):
            if detail is not None:
                detail.update(
                    error=row["last_failure_error"] or latest_run["error"],
                    recorded_at=failed_at,
                    eligible_at=int(eligible_at),
                )
                if streak > 1:
                    detail["backoff_streak"] = streak
            return finish("rate_limit_cooldown", kind="cooldown", target=str(latest_run["id"]),
                          run_id=latest_run["id"], due_at=int(eligible_at))
        # Cooldown elapsed (or disabled) — allow the respawn. Return early
        # so the blocker_auth check below doesn't catch the rate-limit text
        # we stamped on the task; this path intentionally retries forever
        # (cheaply, spaced by the cooldown) until quota returns or a real
        # crash/completion supersedes it.
        return finish(None)

    # 2. Quota / auth blocker: retrying immediately will not help. The
    #    stamped text is only evidence while it is CURRENT:
    #      * a newer run with a non-failure outcome (review_requested,
    #        completed, ...) supersedes it — the column is just history;
    #      * a requeue / lane-change event at/after the failing run means
    #        an operator (or the lifecycle) deliberately put the task back;
    #      * older than the provider cooldown (``next_eligible_at``, else
    #        ended_at + cooldown) it is no longer a blocker — allow a probe
    #        so the breaker can accumulate real failures instead of the
    #        task parking on one stale 429 forever.
    # A plain crash is different: its persisted error includes the worker's
    # last captured output, which is context rather than a diagnosis and may
    # contain benign commands such as ``claude auth status`` (#117097).
    #
    # The text judged is the LATEST ended run's own ``error`` (fallbacks in
    # ``_blocker_evidence``) while the task's stamp still stands; NULLing the
    # stamp is the operator's "retry" (#119070). An infrastructure refusal's
    # text may say 403 too: the host's condition, never the card's blocker.
    err = _blocker_evidence(row["last_failure_error"], latest_run)
    if err and not host_spill and not infrastructure and latest_outcome != "crashed" and _RESPAWN_BLOCKER_RE.search(err):
        if (
            latest_outcome is not None
            and latest_outcome not in _kb._RESPAWN_GUARD_FAILURE_OUTCOMES
        ):
            return finish(None)
        if failed_at is not None and _kb._respawn_guard_failure_reset_after(
            conn, task_id, failed_at,
        ):
            return finish(None)
        eligible_at = _kb._respawn_guard_eligible_at(
            row["next_eligible_at"], failed_at, rl_cooldown,
        )
        if eligible_at is not None and now >= int(eligible_at):
            return finish(None)
        if detail is not None:
            detail.update(
                error=err,
                recorded_at=failed_at,
                eligible_at=int(eligible_at) if eligible_at is not None else None,
            )
        return finish("blocker_auth")

    # Review-lane spawns stop here: a recent completed run and a fresh PR
    # URL comment are the canonical *inputs* to a review handoff (worker
    # opened a PR, then requested review), not signals of duplicate work.
    if lane == "review":
        return finish(None)

    # 3. Completed run within guard window — proof of recent success.
    #    Exception: an explicit re-queue AFTER that success (an operator
    #    dragging done→ready, a dependency re-promotion, an unblock, a
    #    reclaim) is a deliberate "run it again" — honor it instead of
    #    deferring. Without this, a manual done→ready just sits there,
    #    silently held by the guard, until the window elapses.
    success = max((t for t, _ in _rows_since(
        conn, "task_runs", task_id, now - _RESPAWN_GUARD_SUCCESS_WINDOW,
        "AND outcome IN " + _kb._SUCCESS_RUN_OUTCOMES_SQL)), default=None)
    if success is not None and not any(_rows_since(
            conn, "task_events", task_id, success, "AND kind IN ('status', 'promoted', 'unblocked', 'reclaimed')")):
        return finish("recent_success")

    # 4. Recent GitHub PR comments. Guard while ANY referenced PR is open,
    #    unparseable, unqueryable, or beyond this tick's query budget. The
    #    duplicate-PR risk is gone only when ALL referenced PRs are closed.
    #    Exception: a fresh, unconsumed operator requeue AFTER the newest PR
    #    comment means the open PR is the fix-round target, not duplicate
    #    work. Worker dependency_wait followed by promotion grants the same
    #    one-shot continuation. Both are consumed by the next spawn.
    from hermes_cli import kanban_open_pr as op, kanban_records_prs as prs, record_switch

    mode, owned, linked = _row_prs(conn, task_id, record_switch.mode("prs"))
    pr_urls: list[str] = []
    newest_pr_comment_at = 0
    owned_comment_id = 0
    assignee_row = conn.execute(
        "SELECT assignee FROM tasks WHERE id = ?", (task_id,),
    ).fetchone()
    assignee = str(assignee_row["assignee"] or "") if assignee_row else ""
    for commented_at, c in _rows_since(conn, "task_comments", task_id, now - _RESPAWN_GUARD_PR_WINDOW,
                                       cols=", body, author, id", unreadable=now):  # duplicate-PR risk: fail closed
        body = _kb._lossy_text(c["body"]) or ""
        found = [match.group(0) for match in _RESPAWN_GUARD_PR_URL_RE.finditer(body)]
        if mode == "on":
            # Comments still date handoffs, but an unrelated mention cannot
            # supersede a send-back or nominate work for automatic landing.
            named = [(prs._key(*key), url) for url in found if (key := _kb._parse_github_pr_url(url))]
            named = [(key, url) for key, url in named if key in owned]
            found = [url for _, url in named]
            owned.update(named)   # pages and wakes show the comment's spelling, as they do with the switch off
        if found:
            owned_comment_id = max(owned_comment_id, c["id"])
            pr_urls.extend(found)
            # Only the assignee's own PR comment (or the kernel's completion
            # routing comment, author ``kanban``) can supersede a handoff: the
            # reviewer's send-back note and Prism's review posted right after a
            # changes_requested name the same PR but are not the worker acting
            # on it. Counting them held every merge-pass send-back behind
            # active_pr and paged #alerts (t_da538470).
            if c["author"] in {assignee, "kanban"} - {""}:
                newest_pr_comment_at = max(newest_pr_comment_at, commented_at)
    if mode == "on":
        # When a PR was linked is not when the worker acted on it: a webhook or a correction can link it after a
        # send-back that nobody has worked yet, so only the worker's own comments date a handoff. With none, the run
        # that led to the link does: it has worked every handoff before it.
        pr_urls = list(owned.values())
    elif mode == "shadow":
        legacy = set()
        for url in pr_urls:
            key = _kb._parse_github_pr_url(url)
            legacy.add(f"https://github.com/{key[0].lower()}/pull/{key[1]}" if key else "unparseable")
        op.compare_prs(task_id, "respawn_candidates", sorted(legacy), sorted(owned.values()))
    if pr_urls:
        if mode == "on":
            resume = _kb._unused_operator_intent_after_pr(conn, task_id, (owned_comment_id, newest_pr_comment_at))
            newest_pr_comment_at = newest_pr_comment_at or _linking_run_at(conn, task_id, linked)
        else:
            resume = _kb._unused_operator_intent_after_pr(conn, task_id)
        if resume:
            return finish(None)
        # A handoff AFTER the assignee's newest PR comment (operator reassign
        # to a different profile, reviewer changes_requested, a ``sendback``
        # from a PR producer (Forge L0 §2.4), review reopen) names the profile
        # that must now work on THAT PR — a closer or the implementer finishing
        # it, not a duplicate implementation (#111910).
        # Strictly after: a same-second tie stays guarded (fail closed).
        if any(_is_handoff_event(e["kind"], e["payload"]) for _, e in _rows_since(
                conn, "task_events", task_id, newest_pr_comment_at,
                _HANDED_ON_ROWS if mode == "on" else _HANDED_ON,
                cols=", kind, payload", strict=True)):
            return finish(None)
        resolver = pr_state_resolver or _kb._PrStateResolver()
        for url in dict.fromkeys(pr_urls):
            parsed = _kb._parse_github_pr_url(url)
            if parsed is None:
                if detail is not None:
                    detail.update(pr=url, pr_state="unparseable")
                return finish("active_pr")
            repo, number = parsed
            state = resolver.resolve(repo, number)
            if state in {"MERGED", "CLOSED"}:
                continue
            # Another card's PR mentioned here is not this card's work.
            row_owned = prs._key(repo, number) in owned
            other = mode != "on" and _kb._pr_belongs_to_other_card(repo, number, task_id)
            if mode == "shadow":
                op.compare_prs(task_id, "respawn_other", other, not row_owned)
            if other:
                continue
            health = _kb._PR_MERGE_HEALTH_CACHE.get((repo.lower(), int(number))) or {}
            merge_state = health.get("merge_state")
            fixable = _kb._pr_needs_its_worker(repo, number) if state == "OPEN" else None
            if fixable is not None:
                # Only the card's own worker can rebase / fix this PR. Hold
                # only while that worker is alive; a workerless card spawns.
                if _kb._prior_worker_still_alive(conn, task_id) is None:
                    continue
                hold = "worker alive"
            elif health.get("hold_label"):
                hold = _kb.RESPAWN_GUARD_HOLD_LABELLED
            elif merge_state in _kb._PR_MERGEABLE_STATES:
                hold = _kb.RESPAWN_GUARD_HOLD_MERGEABLE
            else:
                hold = "PR merge state unknown"
            if detail is not None:
                detail.update(
                    pr=f"https://github.com/{repo}/pull/{number}",
                    pr_state=state or "unknown",
                    hold=hold,
                    pr_owned=row_owned if mode == "on" else _kb._pr_owned_by_card(repo, number, task_id),
                )
                if mode == "shadow":
                    op.compare_prs(task_id, "respawn_owned", detail["pr_owned"], row_owned)
                if merge_state:
                    detail["merge_state"] = merge_state
                if fixable is not None:
                    detail["pr_needs"] = fixable
            return finish("active_pr")

    return finish(None)


# Before every other rule: a loop of the card that its dead stub never stopped may still work (t_49ce70da).
check_respawn_guard = _klh.after_stop_wait(check_respawn_guard)


_GUARD_TIME_COLS = {"task_runs": "ended_at", "task_events": "created_at", "task_comments": "created_at"}

# Failing outcomes whose ``_record_task_failure`` path stamps ``last_failure_error`` together
# with closing the run: when such a run carries no text of its own, the stamp stands in for it.
_STAMPING_OUTCOMES = frozenset({"spawn_failed", "timed_out", "gave_up", "provider_rejected"})


def _spawn_check(conn, task_id, lane, detail, now):
    from . import kanban_db_waits as waits, kanban_overlap as overlap

    mode = waits.mode() if lane == "ready" else "off"
    kinds = _kb._RESPAWN_GUARD_OPERATOR_REQUEUE_KINDS
    until = None
    if lane == "ready" and mode != "on":
        until = overlap.overlap_hold_until(conn, task_id, kinds)
    rows = ()
    writable = False
    if mode != "off":
        try:
            rows = waits.open_waits(conn, task_id, scope="spawn")
            writable = not conn.execute("PRAGMA query_only").fetchone()[0]
            deadline = waits.spawn_deadline(conn, task_id, rows, now, kinds, writable)
            if mode == "on":
                until = deadline
            elif deadline != (until if until and until > now else None):
                _log.warning("shadow overlap %s: event=%s wait=%s", task_id, until, deadline)
        except (sqlite3.Error, waits.records.RecordsUnreadable, ValueError) as exc:
            _log.warning("%s spawn waits unreadable for %s: %s", mode, task_id, exc)
            if mode == "on":
                return "waits_unreadable", (), False
            writable = False
    if until is not None and now < until:
        if detail is not None:
            detail["eligible_at"] = until
        return "overlap_hold", rows, writable

    return None, rows, writable


def _blocker_evidence(stamp: Any, latest_run: Optional[sqlite3.Row]) -> Optional[str]:
    """Text that may still claim a quota/auth blocker, or None.

    None while the stamp is cleared (the operator's retry latch). Otherwise the latest ended run's
    own ``error``; the stamp stands in when there is no ended run at all (boards migrated from
    ``last_spawn_error``) or the latest run is a stamping failure that recorded no text."""
    if stamp is None:
        return None
    if latest_run is None:
        return _kb._lossy_text(stamp)
    if latest_run["error"] is not None:
        return _kb._lossy_text(latest_run["error"])
    return _kb._lossy_text(stamp) if latest_run["outcome"] in _STAMPING_OUTCOMES else None


def _row_prs(conn: sqlite3.Connection, task_id: str, mode: str) -> tuple[str, dict, list]:
    """``(mode, {PR: url}, [(run, link time)])`` of the PRs the card's rows say it implements. A correction's time
    is 0, not a link time: nobody pushed anything then. Shadow without readable rows has nothing to compare, so it is off."""
    from hermes_cli import kanban_open_pr as op, kanban_records_prs as prs

    if mode == "off":
        return mode, {}, []
    try:
        links = [link for link in prs.prs_for_card(task_id, conn=conn) if link.role == prs.IMPLEMENTS]
    except prs.rec.RecordsUnreadable as exc:
        if mode == "on":
            raise
        op.shadow_unread("respawn", exc)
        return "off", {}, []
    return (mode, {(link.repo, link.number): f"https://github.com/{link.repo}/pull/{link.number}" for link in links},
            [(link.run_id, link.created_at if link.source != "verb" else 0) for link in links])


def _linking_run_at(conn: sqlite3.Connection, task_id: str, linked: list) -> int:
    """Start of the newest run that led to one of the ``linked`` PRs: the run the link names, else the last one
    before it."""
    runs = {run.id: run.started_at for run in _kb.list_runs(conn, task_id)}
    return max((runs.get(run_id) or max((t for t in runs.values() if t <= at), default=0) for run_id, at in linked),
               default=0)


def _rows_since(conn: sqlite3.Connection, table: str, task_id: str, since: int, where: str = "", *,
                cols: str = "", strict: bool = False, unreadable: Optional[int] = None) -> Iterator[tuple[int, Any]]:
    """``(epoch, row)`` for ``task_id``'s ``table`` rows timed at/after ``since`` (after, if ``strict``).
    SQLite sorts TEXT above every INTEGER, so the indexed range also returns every text stamp (written
    outside the mutators, #97455); those are decided on their parsed epoch. An unreadable time is
    dropped (never guards or lifts) unless the caller substitutes ``unreadable``."""
    col = _GUARD_TIME_COLS[table]
    sql = f"SELECT {col}{cols} FROM {table} WHERE task_id = ? {where} AND {col} {'>' if strict else '>='} ?"
    for row in conn.execute(sql, (task_id, since)):
        t = _kb._to_epoch(row[0])
        t = unreadable if t is None else t
        if t is not None and (t > since if strict else t >= since):
            yield t, row


def _is_handoff_event(kind: str, payload: Optional[str]) -> bool:
    """Only an ``assigned`` event that moves the card to a DIFFERENT profile is
    a handoff. A no-op re-assign (dev→dev via CLI/dashboard/``reassign
    --reclaim``), an unassign, or the dispatcher's own
    ``kanban.default_assignee`` write would otherwise lift ``active_pr`` for
    the very implementer that opened the PR. Events without ``from`` (written
    before it was recorded) are not trusted as handoffs — fail closed."""
    if kind != "assigned":
        return True
    data = _kb._json_or(payload, {})
    if not isinstance(data, dict) or data.get("source") == "kanban.default_assignee":
        return False
    to = data.get("assignee")
    return bool(to) and "from" in data and data["from"] != to


from hermes_cli import kanban_db as _kb
from hermes_cli import kanban_db_connect as _kbc
