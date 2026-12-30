"""The review App's ``prism`` commit status is a review, never red CI (t_ba39110a).

On hermes-home#22160, ha-command-router#754 and curator#83 the board said "CI red" and sent the card back to its worker
with ``prism`` as the only red row.
"""

import json
import re
import types
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_pr_freshness as fr
from hermes_cli import kanban_pr_status_kinds as kinds

ROOT = Path(__file__).resolve().parents[2]
HEAD = "a" * 40
APP, OTHER = kinds.REVIEW_APP_BOT, 99
GREEN = {"__typename": "CheckRun", "name": "ci", "status": "COMPLETED", "conclusion": "SUCCESS"}


@pytest.fixture
def gh(monkeypatch):
    """``gh pr view`` and ``gh api .../statuses`` through the real query. ``creator`` None: the list is not readable."""
    world = types.SimpleNamespace(merge="UNSTABLE", rows=[GREEN], state="FAILURE", creator=APP, calls=[])

    def run(cmd, *args, **kwargs):
        world.calls.append(cmd[1])
        if cmd[1] == "api":
            assert cmd[2] == f"repos/o/r/commits/{HEAD}/statuses?per_page=100"
            if world.creator is None:
                return types.SimpleNamespace(returncode=1, stdout="")
            return types.SimpleNamespace(returncode=0, stdout=json.dumps(
                [{"context": "prism", "state": world.state.lower(), "creator": {"id": world.creator}}]))
        prism = {"__typename": "StatusContext", "context": "prism", "state": world.state, "startedAt": "t1"}
        return types.SimpleNamespace(returncode=0, stdout=json.dumps({
            "state": "OPEN", "mergedAt": None, "headRefName": "x/t_00000001-y", "headRefOid": HEAD,
            "mergeStateStatus": world.merge, "statusCheckRollup": [*world.rows, prism]}))

    monkeypatch.setattr(kb, "_PR_HEAD_REF_CACHE", {})
    monkeypatch.setattr(kb, "_PR_MERGE_HEALTH_CACHE", {})
    monkeypatch.setattr(kinds, "_SEEN", {})
    monkeypatch.setattr(kb.subprocess, "run", run)
    return world


def needs():
    assert kb._query_github_pr_state("o/r", 5) == "OPEN"
    return kb._pr_needs_its_worker("o/r", 5)


@pytest.mark.parametrize("merge", ["UNSTABLE", "BLOCKED", "CLEAN"])
@pytest.mark.parametrize("state", ["FAILURE", "PENDING"])
def test_an_open_review_alone_does_not_send_the_card_back(gh, merge, state):
    gh.merge, gh.state = merge, state
    assert needs() is None
    assert kb._PR_MERGE_HEALTH_CACHE[("o/r", 5)]["merge_state"] == ("BLOCKED" if merge == "BLOCKED" else "CLEAN")
    needs()
    assert gh.calls.count("api") == 1  # who set one status is asked once


@pytest.mark.parametrize(("app", "merge", "want", "state"), [
    (kinds.REVIEW_APP, "BLOCKED", None, "BLOCKED"), (kinds.REVIEW_APP, "UNSTABLE", None, "CLEAN"),
    (15368, "BLOCKED", "CI red", "BLOCKED"), (15368, "UNSTABLE", "UNSTABLE", "UNSTABLE"),
    (None, "BLOCKED", None, "BLOCKED"), (None, "UNSTABLE", None, None)])
def test_the_apps_failed_check_run_does_not_send_the_card_back(gh, monkeypatch, app, merge, want, state):
    """The App posts a check run beside its status; ``gh pr view`` does not say which App made it."""
    gh.merge, gh.rows = merge, [GREEN, dict(GREEN, name="prism", conclusion="FAILURE", startedAt="t2")]
    statuses = kb.subprocess.run

    def run(cmd, *args, **kwargs):
        if "/check-runs?check_name=prism&" not in cmd[2]:
            return statuses(cmd, *args, **kwargs)
        return types.SimpleNamespace(returncode=0 if app else 1, stdout=json.dumps(
            {"check_runs": [{"name": "prism", "conclusion": "failure", "app": {"id": app}}]} if app else ""))

    monkeypatch.setattr(kb.subprocess, "run", run)
    assert needs() == want
    assert kb._PR_MERGE_HEALTH_CACHE[("o/r", 5)]["merge_state"] == state


def test_the_name_from_another_creator_is_ci_as_before(gh):
    gh.creator, gh.merge = OTHER, "BLOCKED"
    assert needs() == "CI red"


def test_an_unread_list_is_unknown_not_red_and_is_asked_again(gh):
    gh.creator = None
    assert needs() is None
    assert kb._PR_MERGE_HEALTH_CACHE[("o/r", 5)]["merge_state"] is None
    gh.merge = "DIRTY"
    assert needs() == "DIRTY"
    gh.creator, gh.merge = OTHER, "UNSTABLE"
    assert needs() == "UNSTABLE"


def test_a_red_or_running_check_beside_the_review_still_counts(gh):
    gh.merge, gh.rows = "BLOCKED", [dict(GREEN, conclusion="FAILURE")]
    assert needs() == "CI red"
    gh.merge, gh.rows = "UNSTABLE", [dict(GREEN, status="IN_PROGRESS", conclusion="")]
    assert needs() == "UNSTABLE"


def test_a_red_prism_of_someone_else_under_the_review_still_counts(gh, monkeypatch):
    rows = [{"context": "prism", "state": "failure", "creator": {"id": i}} for i in (APP, OTHER)]
    view = kb.subprocess.run
    monkeypatch.setattr(kb.subprocess, "run", lambda cmd, *a, **k: view(cmd, *a, **k) if cmd[1] != "api"
                        else types.SimpleNamespace(returncode=0, stdout=json.dumps(rows)))
    gh.merge = "BLOCKED"
    assert needs() == "CI red"
    rows[1]["state"] = "success"
    monkeypatch.setattr(kinds, "_SEEN", {})
    monkeypatch.setattr(kb, "_PR_MERGE_HEALTH_CACHE", {})
    assert needs() is None


def test_a_green_review_costs_no_read(gh):
    gh.merge, gh.state = "CLEAN", "SUCCESS"
    assert needs() is None
    assert gh.calls == ["pr"]


@pytest.mark.parametrize(("creator", "state", "other", "want"), [
    (APP, "failure", "success", ""), (APP, "pending", None, ""),
    (OTHER, "failure", "success", "commit status failure"), (None, "failure", None, "commit status failure"),
    (APP, "failure", "failure", "commit status failure"), (APP, "failure", "pending", "commit status pending")])
def test_ci_report_waits_for_prism_not_for_the_fast_tier(creator, state, other, want):
    rows = [{"context": "prism", "state": state, "creator": {"id": creator}}]
    rows += [{"context": "lint/x", "state": other, "creator": {"id": OTHER}}] if other else []

    def gh(path, *flags):
        if path.endswith("/status?per_page=100"):  # GitHub's combined answer names no creator
            return {"state": state, "total_count": len(rows), "statuses": [
                {k: v for k, v in r.items() if k != "creator"} for r in rows]}
        assert path.endswith("/statuses?per_page=100") and flags == ("--jq", "{statuses: .}")
        return {"statuses": rows} if creator else None

    assert fr._ci_report(gh, "o/r", HEAD, [{"name": "ci", "status": "completed", "conclusion": "success"}]) == want


@pytest.mark.parametrize(("current", "history", "want"), [
    # a red lint older than the one page of history still counts
    ([("prism", "failure"), ("lint", "failure")], [("prism", "failure", APP)], "commit status failure"),
    # another creator's `prism` is CI, also when the App's newer row hides it in the combined answer
    ([("prism", "failure")], [("prism", "failure", APP), ("prism", "failure", OTHER)], "commit status failure"),
    ([("prism", "success")], [("prism", "success", APP), ("prism", "failure", OTHER)], "commit status failure"),
    ([("prism", "failure")], [("prism", "failure", APP), ("prism", "success", OTHER), ("prism", "failure", OTHER)], ""),
    # a clean review over a list that was not read, or does not hold it: nothing says what is under it
    ([("prism", "success")], [], "commit status list unreadable"),
    # the page does not hold the current `prism` row: who set it is unknown
    ([("prism", "failure")], [("lint", "success", OTHER)], "commit status failure")])
def test_ci_report_grades_the_current_statuses_and_asks_the_history_only_who(current, history, want):
    def gh(path, *flags):
        if "/statuses?" in path:
            return {"statuses": [{"context": c, "state": s, "creator": {"id": i}} for c, s, i in history]}
        return {"state": current[0][1], "total_count": len(current),
                "statuses": [{"context": c, "state": s} for c, s in current]}

    assert fr._ci_report(gh, "o/r", HEAD, [{"name": "ci", "status": "completed", "conclusion": "success"}]) == want


REVIEW_RUN = {"name": "prism", "status": "completed", "conclusion": "success", "app": {"id": kinds.REVIEW_APP}}
OK_RUN = {"name": "ci", "status": "completed", "conclusion": "success", "app": {"id": 15368}}


@pytest.mark.parametrize(("runs", "want"), [
    ([REVIEW_RUN], "no check runs"),
    ([REVIEW_RUN, dict(OK_RUN, conclusion="skipped")], "no CI result: every check run was skipped"),
    ([dict(REVIEW_RUN, conclusion="failure"), OK_RUN], ""),
    ([dict(REVIEW_RUN, app={"id": 15368}, conclusion="failure"), OK_RUN], "red: prism"),  # the name alone is CI
    ([OK_RUN] * 100 + [dict(OK_RUN, name="e2e", conclusion="failure")], "red: e2e"),  # past the first page
    ([OK_RUN] * 100 * fr.CHECK_PAGES, ""),  # exactly full is the whole list
    ([OK_RUN] * 100 * fr.CHECK_PAGES + [dict(OK_RUN, conclusion="failure")], "check-runs unreadable")])
def test_ci_report_counts_the_real_check_runs_only(runs, want):
    def gh(path, *flags):
        if "/check-runs" not in path:
            return {"state": "pending", "total_count": 0, "statuses": []}
        page = int(path.partition("&page=")[2] or 1)
        return {"total_count": len(runs), "check_runs": runs[(page - 1) * 100:page * 100]}

    assert fr._ci_report(gh, "o/r", HEAD) == want
    assert fr._post_ready_ci(fr._check_runs(gh, "o/r", HEAD) or [], None) is (OK_RUN in runs and "unreadable" not in want)


@pytest.mark.parametrize(("context", "creator", "state", "want"), [
    ("ci/x", OTHER, "success", ""), ("ci/x", OTHER, "failure", "commit status failure"),
    ("prism", APP, "failure", "no CI result: every check run was skipped"),
    ("prism", APP, "success", "no CI result: every check run was skipped"),
    ("fleet/landable/pr-1", OTHER, "success", "no CI result: every check run was skipped"),
    ("prism", OTHER, "failure", "commit status failure")])
def test_ci_that_is_a_commit_status_counts_beside_skipped_jobs(context, creator, state, want):
    def gh(path, *flags):
        row = {"context": context, "state": state}
        if "/statuses?" in path:
            return {"statuses": [dict(row, creator={"id": creator})]}
        return {"state": state, "total_count": 1, "statuses": [row]}

    assert fr._ci_report(gh, "o/r", HEAD, [dict(OK_RUN, conclusion="skipped")]) == want


@pytest.mark.parametrize(("other", "want"), [("success", None), ("failure", "CI red")])
def test_another_apps_prism_run_does_not_make_the_review_red(gh, monkeypatch, other, want):
    rows = [("failure", kinds.REVIEW_APP), (other, 15368)]
    gh.merge, gh.state = "BLOCKED", "SUCCESS"
    gh.rows = [GREEN, *(dict(GREEN, name="prism", conclusion=c.upper()) for c, _ in rows)]
    statuses = kb.subprocess.run
    monkeypatch.setattr(kb.subprocess, "run", lambda cmd, *a, **k: statuses(cmd, *a, **k) if "/check-runs?" not in cmd[2]
                        else types.SimpleNamespace(returncode=0, stdout=json.dumps({"check_runs": [
                            {"name": "prism", "conclusion": c, "app": {"id": i}} for c, i in rows]})))
    assert needs() == want


def test_another_apps_prism_run_that_fails_later_is_not_hidden_by_the_first_answer(monkeypatch):
    runs = [{"name": "prism", "conclusion": "failure", "app": {"id": kinds.REVIEW_APP}},
            {"name": "prism", "conclusion": "success", "app": {"id": 15368}}]
    monkeypatch.setattr(kinds, "_SEEN", {})
    monkeypatch.setattr(kinds.subprocess, "run", lambda *a, **k: types.SimpleNamespace(
        returncode=0, stdout=json.dumps({"check_runs": runs})))

    def red():
        rows = [dict(GREEN, name="prism", conclusion=r["conclusion"].upper(), startedAt=f"t{i}") for i, r in enumerate(runs)]
        payload = {"headRefOid": HEAD, "mergeStateStatus": "BLOCKED", "statusCheckRollup": rows}
        return kb._pr_rollup_is_red(kinds.without_review(payload, "o/r", 5)[1])
    assert red() is False
    runs[1]["conclusion"] = "failure"
    assert red() is True


def test_a_page_without_the_row_is_unknown_and_is_asked_again(monkeypatch):
    rows = [{"context": "lint", "state": "success", "creator": {"id": OTHER}}]
    monkeypatch.setattr(kinds, "_SEEN", {})
    monkeypatch.setattr(kinds.subprocess, "run",
                        lambda *a, **k: types.SimpleNamespace(returncode=0, stdout=json.dumps(rows)))
    payload = {"headRefOid": HEAD, "mergeStateStatus": "UNSTABLE", "statusCheckRollup": [
        GREEN, {"__typename": "StatusContext", "context": "prism", "state": "FAILURE", "startedAt": "t1"}]}
    assert kinds.without_review(payload, "o/r", 5) == (None, [GREEN])
    rows.insert(0, {"context": "prism", "state": "failure", "creator": {"id": APP}})
    assert kinds.without_review(payload, "o/r", 5) == ("CLEAN", [GREEN])


# A new reader of commit statuses asks kanban_pr_status_kinds, or says here why it need not.
READ = re.compile(r"""statusCheckRollup|StatusContext|commits/[^\s"']+/status(?:es)?(?=[?"'\s])""")
ALLOW = {
    "hermes_cli/kanban_pr_acceptance.py": "judges the repository-required contexts only, each by its pinned App",
    "scripts/ci/attribution_merge_group.py": "reads one named context",
    "tools/terminal_tool_background.py": "matches the word in a command line; reads no status",
}


def test_no_reader_of_commit_statuses_skips_the_rule():
    found = set()
    for top in ("hermes_cli", "gateway", "agent", "cron", "tools", "scripts"):
        for path in (ROOT / top).rglob("*.py"):
            code = "\n".join(ln for ln in path.read_text(encoding="utf-8", errors="replace").splitlines()
                             if not ln.lstrip().startswith("#"))
            if READ.search(code) and "kanban_pr_status_kinds import" not in code and path.name != Path(kinds.__file__).name:
                found.add(path.relative_to(ROOT).as_posix())
    assert found == set(ALLOW)
