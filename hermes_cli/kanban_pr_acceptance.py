"""Exact-head GitHub acceptance for explicitly declared PR tasks.

Network work happens outside SQLite transactions. The lifecycle owner persists
receipts only after rechecking the captured run/status/contract under its lock.

``gh`` runs as the card's assignee profile (``profile_home``), not the ambient
login: :func:`_gh_env` resolves that profile's own credentials/config for the
subprocess — a multi-profile host's default ``gh`` login cannot read another
org's private repos (#122689).
"""
from __future__ import annotations

import os
import json
import re
import subprocess
from pathlib import Path
from urllib.parse import quote

_REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
_INTEGRATION_DENIED = "Resource not accessible by integration"
_PR = re.compile(r"https://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/pull/([1-9][0-9]*)")


def validate_contract(value: str | None) -> str:
    if value is None or value == "local-only":
        return "local-only"
    if not isinstance(value, str) or not (_REPO.fullmatch(value) or _PR.fullmatch(value)):
        raise ValueError("completion_contract must be local-only, OWNER/REPO, or an exact GitHub PR URL")
    return value


def _api(endpoint: str, *, query: str | None = None, paginate: bool = False,
         profile_home: str | None = None):
    command = ["gh", "api", endpoint, "--hostname", "github.com"]
    if query is not None:
        command += ["-f", "query=" + query]
    if paginate:
        command += ["--paginate", "--slurp"]
    try:
        result = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True,
                                text=True, encoding="utf-8", errors="replace", timeout=30,
                                check=True, env=_gh_env(profile_home))
    except subprocess.CalledProcessError as exc:
        # 401/403/404 = the login cannot see this repository (wrong profile identity
        # or missing grant), not a transient API failure. Persist only the status
        # code + endpoint, never gh's stderr (credentials/host details).
        denied = re.search(r"HTTP (40[134])", exc.stderr or "")
        if denied:
            raise _GateAuthError(f"HTTP {denied[1]} on {endpoint.split('?')[0]}") from None
        if _INTEGRATION_DENIED in (exc.stderr or ""):
            # GraphQL answers a field-level permission refusal with HTTP 200 + errors, so
            # gh exits 1 without an "HTTP 403" marker: still a login/permission problem.
            raise _GateAuthError(f"integration permission refused on {endpoint.split('?')[0]}") from None
        if exc.returncode == 4:  # gh's authentication-required exit: this profile has no login
            raise _GateAuthError(f"gh has no login for {endpoint.split('?')[0]}") from None
        raise
    value = json.loads(result.stdout)
    if isinstance(value, dict) and value.get("errors"):
        if any((e or {}).get("type") == "FORBIDDEN" for e in value["errors"]):
            raise _GateAuthError(f"integration permission refused on {endpoint.split('?')[0]}")
        raise ValueError("GitHub returned incomplete GraphQL evidence")
    return value


class _GateAuthError(RuntimeError):
    """gh was refused at HTTP 401/403/404 (or GraphQL returned no repository):
    this profile's login cannot see the repo — an identity problem to fix, not
    an infrastructure blip to retry."""


# Every key gh can read a login from, github.com and GitHub Enterprise alike. All of them are
# dropped from the launcher's env for a routed child; only _GH_GITHUB_LOGIN_KEYS come back.
_GH_LOGIN_KEYS = (
    "GH_TOKEN",
    "GITHUB_TOKEN",
    "GH_ENTERPRISE_TOKEN",
    "GITHUB_ENTERPRISE_TOKEN",
    "GH_HOST",
    "GH_CONFIG_DIR",
)
# Every call here targets github.com (`--hostname github.com`, github.com PR URLs), where gh
# ignores the enterprise token vars and GH_HOST. So only these are re-added from the profile, and
# only these prove a login: an enterprise-only profile must still get the fail-closed pin below,
# or gh falls through to the launcher's ~/.config/gh/hosts.yml for github.com.
_GH_GITHUB_LOGIN_KEYS = ("GH_TOKEN", "GITHUB_TOKEN", "GH_CONFIG_DIR")
# Not a login, but gh cannot reach github.com without them where the profile's .env sets them
# (a proxy in .env is documented; a routed child loses the launcher's .env copy).
_GH_TRANSPORT_KEYS = ("HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY", "NO_PROXY", "https_proxy",
                      "http_proxy", "all_proxy", "no_proxy", "SSL_CERT_FILE", "SSL_CERT_DIR")


def _gh_env(profile_home: str | None) -> dict[str, str] | None:
    """Child env for ``gh``: the card's profile identity when one is resolvable.

    The completion boundary runs in the worker (assignee), the CLI, or a
    reviewer/dispatcher turn, so an ambient ``gh`` login is whichever process
    happened to call it (#122689). gh needs only its own login, so the env keeps
    the provider scrub — ``served_profile_child_env(inherit_credentials=False)``,
    its "caller re-adds the few keys the child needs" contract — and re-adds
    exactly gh's github.com login keys (``_GH_GITHUB_LOGIN_KEYS``) from the target profile's own secret scope
    instead of overlaying the whole scope (#134669: the gh child never needs
    the assignee's provider keys or adapter secrets).
    ``None`` keeps the ambient env — unassigned cards behave exactly as before.
    """
    if not profile_home:
        return None
    from agent.secret_scope import build_profile_secret_scope
    from terminal_backends.local import _is_routed_home, hermes_subprocess_env, served_profile_child_env
    base = hermes_subprocess_env(inherit_credentials=False)
    routed = _is_routed_home(profile_home)
    if routed:
        # The launcher's own gh login must not reach the child: GH_TOKEN/GITHUB_TOKEN are
        # already scrubbed by hermes_subprocess_env, but the enterprise trio (GH_HOST,
        # GH_/GITHUB_ENTERPRISE_TOKEN) is on no strip list, and a surviving ambient token
        # would reach the child (#122689, the GHE case). The target's own github.com login keys
        # are re-added from its secret scope below.
        for key in _GH_LOGIN_KEYS:
            base.pop(key, None)
    env = served_profile_child_env(base=base, target_home=profile_home, inherit_credentials=False)
    scope = build_profile_secret_scope(Path(profile_home))
    env.update((key, scope[key]) for key in _GH_GITHUB_LOGIN_KEYS if scope.get(key))
    env.update((key, scope[key]) for key in _GH_TRANSPORT_KEYS if key in scope)  # NO_PROXY= clears
    if not routed and not (env.keys() & {"GH_TOKEN", "GITHUB_TOKEN"}):
        # The target IS the launch profile: hermes_subprocess_env scrubs GH_TOKEN/GITHUB_TOKEN unconditionally and
        # the scope restores only .env / external-source values, so a token injected by the shell or the service
        # unit (how the gateway itself is logged in) was dropped and the verifier ran unauthenticated: a private
        # repo read "unreadable" and the refusal was silently skipped (Prism d637c235ac85). Our own process's
        # credentials are this profile's credentials; keep them.
        for key in ("GH_TOKEN", "GITHUB_TOKEN"):
            if os.environ.get(key):
                env[key] = os.environ[key]
    if routed and not (env.keys() & set(_GH_GITHUB_LOGIN_KEYS)):
        # HOME/XDG_CONFIG_HOME are still the launch process's: without a login of its own the
        # child would fall through to ~/.config/gh/hosts.yml — the ambient login. Pin gh's config
        # to a profile-owned dir so it fails "not logged in" (exit 4 -> auth) instead.
        env["GH_CONFIG_DIR"] = str(Path(profile_home) / "gh")
    return env


def _is_human_lane(assignee: str | None) -> bool:
    """``human`` / ``human:<name>``: the review lane's operator sentinel, not a profile."""
    from hermes_cli.kanban_db import is_human_reviewer
    return is_human_reviewer(assignee)


def _is_review_hold(assignee: str | None) -> bool:
    """The configured ``kanban.review_hold_assignee`` holder: a machine sentinel, not a profile."""
    from hermes_cli.kanban_db import is_review_hold_assignee
    return is_review_hold_assignee(assignee)


def _assignee_profile_home(assignee: str | None) -> str | None:
    """Home whose ``gh`` login must read the contract repo — the assignee's, resolved
    exactly as the dispatcher resolves the worker's home — or None so the ambient login
    is used: unassigned cards, and the ``human``/``human:<name>`` review lane, which has
    no profile by design and completes as the operator. Any other assigned card whose
    profile cannot be resolved is an identity failure (``auth``), never a silent
    fall-through to the ambient login."""
    if not assignee or _is_human_lane(assignee):
        return None
    from hermes_cli.profiles import normalize_profile_name, resolve_profile_env
    try:
        return resolve_profile_env(normalize_profile_name(assignee))
    except (FileNotFoundError, ValueError):
        raise _GateAuthError(f"assignee profile {assignee!r} cannot be resolved") from None


def collect_acceptance(contract: str, published_pr: str | None,
                       assignee: str | None = None, *, checks_wait: bool = False) -> dict:
    receipt = {"ok": False, "classification": "missing", "head_sha": None,
               "pr_url": published_pr, "checks": [],
               "recovery": "Fix required failures, rerun infrastructure checks or wait, then retry completion. "
                           "Use kanban_block if human input is needed; receipts remain on the task event log."}
    human_lane = bool(assignee) and _is_human_lane(assignee)
    review_hold = checks_wait or (bool(assignee) and not human_lane and _is_review_hold(assignee))
    if human_lane and not checks_wait:
        receipt["login"] = "ambient (human lane)"
    elif review_hold:
        receipt["login"] = "ambient (review hold)"
    stage = "resolve login"
    try:
        # The review-hold holder is a sentinel, not a profile: read as the ambient login, here only
        # (the pre-PR verifier shares _assignee_profile_home and must keep refusing it), and accept
        # only a MERGED PR below (t_73168f17, Prism 85ad459012cd / 9eb414531cc0).
        profile_home = None if review_hold else _assignee_profile_home(assignee)
        declared = _PR.fullmatch(contract)
        url = contract if declared else published_pr
        match = _PR.fullmatch(url or "")
        if not match or (not declared and match[1] != contract) or (declared and published_pr and published_pr != contract):
            receipt["detail"] = "Supply metadata.published_pr matching the persisted completion contract."
            return receipt
        repo, number = match[1], int(match[2])
        receipt["pr_url"] = url
        owner, name = repo.split("/")
        # Branch protection is read over REST below: GraphQL's branchProtectionRule needs
        # Administration:read, which the fleet's GitHub App token does not hold (t_b5b407c8).
        query = (f'{{repository(owner:{json.dumps(owner)},name:{json.dumps(name)})'
                 f'{{pullRequest(number:{number:d}){{headRefOid baseRefName state}}}}}}')
        stage = "read pull request (graphql)"
        repository = _api("graphql", query=query, profile_home=profile_home)["data"]["repository"]
        if repository is None:
            # A private repo the login cannot read resolves to null, not an error.
            raise _GateAuthError(f"HTTP 404 on graphql {repo}")
        pr = repository["pullRequest"]
        sha, branch = pr["headRefOid"], pr["baseRefName"]
        receipt["head_sha"] = sha
        if not re.fullmatch(r"[0-9a-f]{40}", sha) or pr["state"] not in {"OPEN", "MERGED"}:
            raise ValueError("PR is closed or current head is unavailable")
        if review_hold and pr["state"] != "MERGED":
            receipt.update(classification="pending", stage=stage,
                           detail=f"The card is in the review hold ({assignee!r}) and its PR has not merged "
                                  f"(state {pr['state']}).",
                           recovery="It completes when the PR merges, or after an operator takes the card.")
            return receipt
        stage = "read branch protection"
        branch_obj = _api(f"repos/{repo}/branches/{quote(branch, safe='')}", profile_home=profile_home)
        protection = branch_obj.get("protection") or {}
        # Absence of required checks is a positive read, never a missing field (Prism 3dda6c19e7d5): a branch that
        # reports ``protected`` without a readable ``protection`` body (reduced token, API shape change) must not
        # look like an unprotected branch, or a contract repo lands with no CI evidence at all.
        protected = branch_obj.get("protected")
        if protected is True and not protection.get("required_status_checks"):
            raise ValueError("branch is protected but its required checks are unreadable")
        if protected is None and not protection:
            raise ValueError("branch protection status is unreadable (no `protected` flag)")
        checks_cfg = protection.get("required_status_checks") or {}
        required = {(r["context"], r.get("app_id")) for r in checks_cfg.get("checks", [])}
        if set(checks_cfg.get("contexts", [])) - {c for c, _ in required}:
            # A context listed without its ``checks`` entry has an undeterminable app binding;
            # treating it as unpinned would let any producer's same-named check satisfy it.
            raise ValueError("required context without an app binding in branch protection")
        stage = "read branch rulesets"
        rules = _api(f"repos/{repo}/rules/branches/{quote(branch, safe='')}?per_page=100",
                     paginate=True, profile_home=profile_home)
        for page in rules:
            for rule in page:
                if rule["type"] == "required_status_checks":
                    required.update((r["context"], r.get("integration_id"))
                                    for r in rule["parameters"]["required_status_checks"])
        receipt["required"] = [{"context": c, "app_id": a} for c, a in sorted(required, key=str)]
        if not required:
            receipt.update(ok=True, classification="local-only",
                           detail="no repository-required checks: local-only",
                           recovery="")
            return receipt
        stage = "read check runs and statuses"
        pages = _api(f"repos/{repo}/commits/{sha}/check-runs?per_page=100&filter=latest",
                     paginate=True, profile_home=profile_home)
        runs = [run for page in pages for run in page["check_runs"]]
        if len({r["id"] for r in runs}) != pages[0]["total_count"]:
            raise ValueError("Incomplete check-run pagination")
        statuses = [{**s, "sha": sha} for page in _api(f"repos/{repo}/commits/{sha}/statuses?per_page=100",
                                                       paginate=True, profile_home=profile_home) for s in page]
        outcomes = []
        operator_candidate = None
        app_ids: dict[str, int | None] = {}
        for context, app_id in sorted(required, key=str):
            matching = [r for r in runs if r["name"] == context and
                        (app_id in (None, -1) or r["app"]["id"] == app_id)]
            # A status satisfies an unpinned context; a pinned context only when the pinned
            # app's own bot posted it (GitHub accepts that; a human/other-app status is the spoof).
            observed = [s for s in statuses if s["context"] == context]
            latest = max(observed, key=lambda s: s["id"]) if observed else None
            legacy = [s for s in observed
                      if app_id in (None, -1) or _status_app_id(s, app_ids, profile_home) == app_id]
            selected = matching + ([max(legacy, key=lambda s: s["id"])] if legacy else [])
            if not selected:
                if latest and app_id not in (None, -1) and not (latest.get("creator") or {}).get("login"):
                    # No creator on the status: neither the pinned app's nor provably somebody else's. A named
                    # creator that is not the pin's bot (human, other app, unresolvable slug) stays ``missing``.
                    outcomes.append(_record_unverifiable_status(receipt, latest, sha, app_id))
                    continue
                outcomes.append("missing")
                receipt["checks"].append({"name": context, "classification": "missing", "head_sha": sha})
                if context == _ATTR_CONTEXT:
                    # Operator-lane fleet-merge posts this status as the operator's USER, not the
                    # pinned app (t_653fa01f). Evidence only; accepted below on a MERGED PR.
                    users = [s for s in statuses if s["context"] == context
                             and (s.get("creator") or {}).get("type") == "User"]
                    if users:
                        operator_candidate = max(users, key=lambda s: s["id"])
            for check in selected:
                is_run = "conclusion" in check
                outcome = check.get("conclusion") if is_run else check["state"]
                classification = _classify(check, sha, outcome, is_run)
                outcomes.append(classification)
                entry = {"name": context, "id": check["id"],
                    "url": check.get("html_url") or check.get("target_url"),
                    "head_sha": check.get("head_sha", check.get("sha")),
                    "classification": classification, "conclusion": outcome}
                if not is_run:
                    entry["satisfied_by"] = f"status({(check.get('creator') or {}).get('login')})"
                receipt["checks"].append(entry)
        # Re-read after all pages: old-head successes are never transferable.
        stage = "re-read pull request"
        current = _api(f"repos/{repo}/pulls/{number}", profile_home=profile_home)
        if current["head"]["sha"] != sha or current["base"]["ref"] != branch or (current["state"] == "closed" and not current.get("merged")):
            receipt.update(classification="stale", detail="PR head/base changed while collecting evidence; retry.")
            return receipt
        canonical = ((current.get("base") or {}).get("repo") or {}).get("full_name")
        if canonical and canonical.lower() != repo.lower():
            # Transferred/renamed repo: GitHub resolved the contract's name to this repository.
            # Recorded for audit only; the contract itself is never rewritten.
            receipt["canonical_repo"] = canonical
        if current.get("merged") and operator_candidate and current["head"]["sha"] == sha:
            stage = "verify operator-lane attribution"
            accepted = _operator_lane_attribution(repo, number, sha, operator_candidate, profile_home)
            if accepted:
                for entry in receipt["checks"]:
                    if entry["name"] == _ATTR_CONTEXT and entry["classification"] == "missing":
                        entry.update(accepted)
                        outcomes.remove("missing")
                        outcomes.append("success")
                        break
        attr_missing = any(e["name"] == _ATTR_CONTEXT and e["classification"] == "missing" for e in receipt["checks"])
        # A user-posted attribution status on this head (any state; the operator-lane path above
        # owns it) is an explicit verdict: a retroactive record never overrides it (Prism dbe6b95e2c87).
        if current.get("merged") and attr_missing and operator_candidate is None and current["head"]["sha"] == sha:
            stage = "verify retroactive attribution"
            retro = _retroactive_attribution(repo, canonical or repo, number, sha, current, profile_home)
            if retro:
                for entry in receipt["checks"]:
                    if entry["name"] == _ATTR_CONTEXT and entry["classification"] == "missing":
                        entry.update(classification="waived", retroactive_attribution=retro)
                        outcomes.remove("missing")
                        outcomes.append("success")
                        break
        if current.get("merged") and "missing" in outcomes and set(outcomes) <= {"success", "missing"}:
            stage = "verify break-glass landing evidence"
            waiver = _break_glass_waiver(repo, canonical or repo, number, sha, current, receipt["checks"], profile_home)
            if waiver:
                receipt["waiver"] = waiver
                for entry in receipt["checks"]:
                    if entry["classification"] == "missing" and entry["name"] in waiver["contexts"]:
                        entry["classification"] = "waived"
                outcomes = ["success" if x == "missing" else x for x in outcomes]
        receipt["classification"] = next((x for x in outcomes if x != "success"), "missing" if not outcomes else "success")
        receipt["ok"] = receipt["classification"] == "success"
        if receipt["classification"] == "missing" and not receipt.get("detail"):
            absent = [c["name"] for c in receipt["checks"] if c["classification"] == "missing"]
            receipt["detail"] = (f"Required checks absent on head {sha[:12]}: {', '.join(absent)}. Run them on this head, "
                                 "or land through fleet-merge --break-glass with a green off-box receipt for this head.")
        return receipt
    except _GateAuthError as exc:
        login = (f"assignee profile {assignee!r}'s gh login" if assignee and not (human_lane or review_hold)
                 else "the ambient gh login")
        receipt.update(classification="auth", stage=stage,
                       detail=f"GitHub refused the acceptance read at stage '{stage}' ({exc}) as {login}; "
                              "fix that profile's GitHub credentials/access to the repository, then retry completion.")
        return receipt
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError, IndexError) as exc:
        # Never persist gh stderr (credentials/host details); the failed stage + error type are actionable.
        receipt.update(classification="infra", stage=stage, error_type=type(exc).__name__,
                       detail=f"GitHub acceptance evidence unavailable or incomplete at stage '{stage}' "
                              f"({type(exc).__name__}); check gh authentication/API access and retry.")
        return receipt


_RECEIPT_RCS = ("ruff_rc", "pytest_rc", "semgrep_rc", "gitleaks_rc")
_ATTR_CONTEXT = "fleet/attribution"
_OPERATOR_LANES = ("review", "operator")
# fleet-merge.sh set_attr_status: "by $AGENT lane $LANE gate $GATE_KIND" (cut at 140 chars).
_ATTR_DESC = re.compile(r"by (\S+) lane (\S+) gate \S")
_MERGED_BY = re.compile(r"\U0001f916 merged-by: (\S+) · lane: (\S+) · ")


def _operator_lane_attribution(repo: str, number: int, sha: str, status: dict,
                               profile_home: str | None) -> dict | None:
    """Accept a USER-posted ``fleet/attribution`` on a MERGED PR as the operator lane's (t_653fa01f).

    fleet-merge on the operator/review lane posts the status as the operator's GitHub user, not
    the pinned lander app, so the pin reads it as absent and an admin-merged card can never close.
    Every link must hold, else None (the context stays ``missing``):
    - the latest user-posted status for the context is ``success`` on this head;
    - its description is fleet-merge's ``by <agent> lane <review|operator> gate <kind>``;
    - ``<agent>`` is in ``<hermes root>/config/operator-approvers.json`` ``approvers`` AND the posting
      GitHub login is in its ``operator_logins`` (Prism de7aacbaa810: the text alone is spoofable);
    - the SAME account posted fleet-merge's ``🤖 merged-by: <agent> · lane: <lane> ·`` comment.
    The caller only asks when GitHub says the PR is merged at this head.
    """
    from hermes_constants import get_default_hermes_root
    login = (status.get("creator") or {}).get("login")
    match = _ATTR_DESC.match(status.get("description") or "")
    if (not login or not match or match[2] not in _OPERATOR_LANES
            or _classify(status, sha, status.get("state"), False) != "success"):
        return None
    agent, lane = match[1], match[2]
    try:
        cfg = json.loads((Path(get_default_hermes_root()) / "config" / "operator-approvers.json")
                         .read_text(encoding="utf-8-sig"))
        approvers = cfg.get("approvers") if isinstance(cfg, dict) else None
    except (OSError, ValueError):
        return None
    if not isinstance(approvers, list) or agent not in approvers:
        return None
    # Prism de7aacbaa810: bind the GitHub LOGIN to the operator, not just the agent name in the text any
    # write-access user could post. `operator_logins` lists the accounts fleet-merge posts as on the
    # operator lanes; absent or empty -> no user-posted attribution is ever accepted (fail closed).
    logins = cfg.get("operator_logins") if isinstance(cfg, dict) else None
    if not isinstance(logins, list) or login not in logins:
        return None
    pages = _api(f"repos/{repo}/issues/{number}/comments?per_page=100", paginate=True, profile_home=profile_home)
    for comment in (c for page in pages for c in page):
        found = _MERGED_BY.match(comment.get("body") or "")
        if ((comment.get("user") or {}).get("login") == login and found
                and found[1] == agent and found[2] == lane):
            return {"id": status["id"], "url": status.get("target_url"), "head_sha": sha,
                    "classification": "success", "conclusion": "success",
                    "satisfied_by": f"operator-lane status({login})",
                    "operator_lane": {"agent": agent, "lane": lane, "login": login,
                                      "comment_id": comment.get("id"), "comment_url": comment.get("html_url")}}
    return None


def _retroactive_attribution(repo: str, canonical: str, number: int, sha: str, current: dict,
                             profile_home: str | None) -> dict | None:
    """Accept ``fleet/attribution`` ABSENT on a PR merged outside fleet-merge, on its retroactive record.

    ``fleet-merge --record-only`` on a MERGED PR writes the attribution comment and ledger row but
    never posts the status (retroactive != reviewed), so such a card could never close (t_d6b1d123).
    Only the attribution context is satisfied here, never CI: other missing/failed checks keep their
    classification. Every link must hold, else None:
    - GitHub says the PR is merged at this head, by ``merged_by``;
    - ``<hermes root>/state/merge-ledger.jsonl`` has fleet-merge's ``record-only`` row with
      ``gate_kind`` ``retroactive`` for the canonical OWNER/REPO, this PR and head, ``by`` an approver
      in ``config/operator-approvers.json`` on an operator lane;
    - the same ledger has an exact-head ``operator_coverage`` APPROVE for this PR by an approver
      (the head was reviewed, not merely attributed);
    - ``merged_by`` (or a listed ``operator_logins`` account) posted the matching
      ``🤖 merged-by: <by> · lane: <lane> ·`` comment.
    """
    from hermes_constants import get_default_hermes_root
    merger = (current.get("merged_by") or {}).get("login")
    if not merger or current["head"]["sha"] != sha:
        return None
    hermes_root = Path(get_default_hermes_root())
    try:
        cfg = json.loads((hermes_root / "config" / "operator-approvers.json").read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    approvers = cfg.get("approvers") if isinstance(cfg, dict) else None
    logins = cfg.get("operator_logins") if isinstance(cfg, dict) else None
    if not isinstance(approvers, list) or not approvers:
        return None
    record = approval = latest_cov = None
    try:
        with (hermes_root / "state" / "merge-ledger.jsonl").open(encoding="utf-8", errors="replace") as fh:
            for line in fh:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                # fleet-merge writes GitHub's canonical OWNER/REPO, so the compare is byte-exact.
                if not isinstance(row, dict) or row.get("repo") != canonical or str(row.get("pr")) != str(number):
                    continue
                if (row.get("action") == "record-only" and row.get("gate_kind") == "retroactive"
                        and row.get("head") == sha and row.get("by") in approvers
                        and row.get("lane") in _OPERATOR_LANES):
                    record = row
                cov = row.get("operator_coverage")
                if isinstance(cov, dict) and cov.get("head_sha") == sha:
                    latest_cov = cov  # the newest verdict at this head decides (Prism 61279c7e7bcd)
    except OSError:
        return None
    if (isinstance(latest_cov, dict) and latest_cov.get("verdict") == "APPROVE"
            and latest_cov.get("by") in approvers):
        approval = latest_cov
    if not record or not approval:
        return None
    authors = {merger, *(logins if isinstance(logins, list) else [])}
    pages = _api(f"repos/{repo}/issues/{number}/comments?per_page=100", paginate=True, profile_home=profile_home)
    for comment in (c for page in pages for c in page):
        found = _MERGED_BY.match(comment.get("body") or "")
        if ((comment.get("user") or {}).get("login") in authors and found
                and found[1] == record["by"] and found[2] == record["lane"]):
            return {"kind": "retroactive-record-only", "merged_by": merger, "by": record["by"],
                    "lane": record["lane"], "ledger_attempt_id": record.get("attempt_id"),
                    "ledger_ts": record.get("ts"), "approve_by": approval.get("by"),
                    "comment_id": comment.get("id"), "comment_url": comment.get("html_url")}
    return None


def _break_glass_waiver(repo: str, canonical: str, number: int, sha: str, current: dict,
                        checks: list, profile_home: str | None) -> dict | None:
    """Waive required contexts ABSENT on a MERGED head, only on audited break-glass landing evidence.

    Every link is bound to this exact repository/PR/head; anything short of all of them is no
    waiver (the card stays ``missing``):
    - GitHub says the PR is merged at this head, by ``merged_by``;
    - that same account posted the fleet-merge attribution comment (``🤖 merged-by:``) naming
      ``offbox-security-receipt: <path>`` and listing each waived context as a whole
      ``<ctx> (required, ABSENT on head)`` element of ``red-ci allowed [...]``;
    - fleet-merge's landing ledger (``<hermes root>/state/merge-ledger.jsonl``) has a ``merge`` row
      for the canonical OWNER/REPO, this PR and head, naming that same receipt: the receipt file
      carries only the repo basename, so the ledger row is what binds the owner;
    - the receipt lives under ``<hermes root>/var/ci-box/``, names this head and
      ``<repo-name>-<pr>-<head12>``, and every gate rung is rc=0 -- except a red pytest rung when
      that ledger row carries fleet-merge's ``accept_red_receipt`` naming a 40-hex base sha
      (kind ``break-glass-offbox-accepted-red``); ruff/semgrep/gitleaks are never overridable.
    Failed, pending and stale checks are never waived: only absence on an operator break-glass merge.
    """
    from hermes_constants import get_default_hermes_root
    merger = (current.get("merged_by") or {}).get("login")
    if not merger or current["head"]["sha"] != sha:
        return None
    absent = {c["name"] for c in checks if c["classification"] == "missing"}
    if any(" (required, ABSENT on head)" in c["name"] or ")]: " in c["name"] for c in checks):
        # A context name carrying the list's own delimiters makes the attribution list ambiguous.
        return None
    pages = _api(f"repos/{repo}/issues/{number}/comments?per_page=100", paginate=True, profile_home=profile_home)
    hermes_root = Path(get_default_hermes_root())
    root = (hermes_root / "var" / "ci-box").resolve()
    for comment in (c for page in pages for c in page):
        body = comment.get("body") or ""
        if (comment.get("user") or {}).get("login") != merger or not body.startswith("\U0001f916 merged-by:"):
            continue
        path = re.search(r"offbox-security-receipt: (\S+)", body)
        start = body.find("red-ci allowed [")
        if not path or start < 0:
            continue
        # fleet-merge writes "red-ci allowed [<e1>,<e2>]: <reason>"; every element ends in ")",
        # so the list ends at the first ")]: " and the free-text reason can never supply an element.
        allowed = body[start + len("red-ci allowed ["):]
        end = allowed.find(")]: ")
        if end < 0:
            continue
        listed = allowed[:end + 1]
        # An element starts the list or follows the COMPLETE previous element suffix
        # "(required, ABSENT on head),", so punctuation inside another name ("lint,<ctx>",
        # "lint),<ctx>") can never read as a listing of <ctx>.
        if not all(re.search(r"(?:^|\(required, ABSENT on head\),)"
                             + re.escape(ctx + " (required, ABSENT on head)") + r"(?=,|$)", listed)
                   for ctx in absent):
            continue
        evidence = _read_offbox_receipt(Path(path[1]), root, canonical.split("/")[1], number, sha)
        if not evidence:
            continue
        landing = _landing_record(hermes_root / "state" / "merge-ledger.jsonl", canonical, number, sha,
                                  evidence["receipt"])
        if not landing:
            continue
        kind = "break-glass-offbox"
        override = landing.pop("accept_red_receipt", None)
        if "receipt_pytest_rc" in evidence:
            # fleet-merge --accept-red-receipt: a red pytest rung only, overridden on THIS ledger row
            # by text naming the 40-hex base sha where the same red already stands.
            base = re.search(r"(?<![0-9a-f])[0-9a-f]{40}(?![0-9a-f])", override if isinstance(override, str) else "")
            if not base:
                continue
            kind, evidence = "break-glass-offbox-accepted-red", {**evidence, "accepted_red_base": base[0]}
        return {"kind": kind, "merged_by": merger, "comment_id": comment.get("id"),
                "comment_url": comment.get("html_url"), "contexts": sorted(absent), **evidence, **landing}
    return None


def _landing_record(ledger: Path, canonical: str, number: int, sha: str, receipt: str) -> dict | None:
    """fleet-merge's ``merge`` ledger row for exactly OWNER/REPO#number@sha naming ``receipt``."""
    try:
        with ledger.open(encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if sha not in line:
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if (isinstance(row, dict) and row.get("action") == "merge" and row.get("head") == sha
                        and row.get("pr") == number and str(row.get("repo", "")).lower() == canonical.lower()
                        and _resolved(row.get("receipt_path")) == receipt):
                    return {"ledger_repo": row["repo"], "ledger_attempt_id": row.get("attempt_id"),
                            "ledger_ts": row.get("ts"), "accept_red_receipt": row.get("accept_red_receipt")}
    except OSError:
        return None
    return None


def _resolved(path) -> str | None:
    if not isinstance(path, str) or not path:
        return None
    try:
        return str(Path(path).expanduser().resolve(strict=True))
    except (OSError, RuntimeError):
        return None


def _read_offbox_receipt(path: Path, root: Path, repo_name: str, number: int, sha: str) -> dict | None:
    import hashlib
    try:
        resolved = path.expanduser().resolve(strict=True)
        resolved.relative_to(root)
        raw = resolved.read_bytes()
    except (OSError, RuntimeError, ValueError):
        return None
    fields = {}
    for line in raw.decode("utf-8", "replace").splitlines():
        key, sep, value = line.partition("=")
        if sep and key and not key.startswith(" ") and key not in fields:
            fields[key] = value.strip()
    if fields.get("head") != sha or fields.get("tree") != f"{repo_name}-{number}-{sha[:12]}":
        return None
    # Security rungs are never overridable; a red pytest rung is reported for the caller to bind
    # to a fleet-merge --accept-red-receipt ledger override (fleet-merge.sh step 1a0).
    if any(fields.get(rc) != "0" for rc in _RECEIPT_RCS if rc != "pytest_rc"):
        return None
    evidence = {"receipt": str(resolved), "receipt_sha256": hashlib.sha256(raw).hexdigest()}
    pytest_rc = fields.get("pytest_rc") or ""
    if not pytest_rc.isdigit():
        return None
    if pytest_rc != "0":
        evidence["receipt_pytest_rc"] = pytest_rc
    return evidence


def _status_app_id(status: dict, cache: dict, profile_home: str | None) -> int | None:
    """App id behind a commit status's creator, or None for a human/unresolvable creator.

    Statuses carry no app id; a GitHub App's bot user is ``<app-slug>[bot]`` (type ``Bot``),
    and ``GET /apps/{slug}`` is public, so the slug resolves to the id the rule pins."""
    creator = status.get("creator") or {}
    login = creator.get("login") or ""
    if creator.get("type") != "Bot" or not login.endswith("[bot]"):
        return None
    slug = login[: -len("[bot]")]
    if slug not in cache:
        try:
            cache[slug] = _api(f"apps/{quote(slug, safe='')}", profile_home=profile_home).get("id")
        except (_GateAuthError, subprocess.CalledProcessError):
            cache[slug] = None
    return cache[slug]


def _record_unverifiable_status(receipt: dict, status: dict, sha: str, app_id: int) -> str:
    """Retain observed status evidence without treating an actor as an App."""
    classification = "unverifiable_app"
    receipt["checks"].append({
        "name": status["context"], "id": status["id"], "url": status.get("target_url"),
        "head_sha": sha, "classification": classification,
        "conclusion": status["state"], "required_app_id": app_id,
    })
    receipt["detail"] = (
        "A required context exists as a commit status, but GitHub's status API does not "
        "expose its originating GitHub App ID; the configured app pin cannot be verified."
    )
    receipt["recovery"] = (
        "Obtain authoritative GitHub App attribution before retrying completion; "
        "do not remove the source pin or force completion. Use kanban_block to retain "
        "the task and workspace while this native capability is unavailable."
    )
    return classification


def _classify(check: dict, sha: str, outcome: str | None, is_run: bool) -> str:
    if check.get("head_sha", check.get("sha")) != sha:
        return "stale"
    if is_run and check.get("status") != "completed":
        return "pending"
    if outcome is None:
        return "infra"
    return {"success": "success", "failure": "failure", "error": "infra", "pending": "pending"}.get(outcome, "infra")
