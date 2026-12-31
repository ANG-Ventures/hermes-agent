"""The gateway's first reads in a wake helper's brief (t_a4c738df): the card, its PR, checks, files, diff and the row's
rules, behind ``delegation.boomerang.wake_child.brief_facts``. Every test drives the real ``run_entry`` against a temp
board; GitHub is a dict behind the ``gh`` child process, the child is the ``run_child`` seam."""
from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
import threading
import time
from types import SimpleNamespace

import pytest

from gateway import kanban_boomerang_wake as ah
from hermes_cli import kanban_db as kb
from tests.gateway.test_kanban_boomerang_wake_dispatch import (  # noqa: F401  (env is a fixture)
    _REAL_RUN_ENTRY, REPO, WORKER_SID, _card, _claimed_entry, _claims, _verdict, _worker_close, env,
)
from tests.gateway.test_kanban_wake_child_hook_pass import _delegate, _parent

HEAD = "a" * 40
PULL = f"repos/{REPO}/pulls/71"
HEADING = "\nREAD FOR YOU BY THE GATEWAY\n"


def _file(name, patch, status="modified"):
    return {"filename": name, "status": status, "additions": 1, "deletions": 0, "patch": patch,
            "contents_url": f"https://api.github.com/repos/{REPO}/contents/{name}?ref={HEAD}"}


@pytest.fixture
def github(monkeypatch):
    """``path without its query -> answer``; a callable answer is called, an absent path is a 404. ``logins``: the
    tokens that may read, None = any."""
    answers = {
        PULL: {"title": "Fix the reader", "state": "open", "merged_at": None, "draft": False, "labels": [{"name": "hold"}],
               "head": {"sha": HEAD, "ref": "fix/reader"}, "base": {"ref": "main", "sha": "c" * 40}, "mergeable_state": "blocked",
               "additions": 2, "deletions": 0, "changed_files": 2},
        f"{PULL}/files": [_file("gateway/reader.py", "@@ -1 +1,2 @@\n+READER_LINE"), _file("tests/test_reader.py", "+TEST_LINE")],
        f"repos/{REPO}/commits/{HEAD}/check-runs": {"check_runs": [
            {"id": 1, "name": "lint", "conclusion": "failure", "html_url": "https://ci/lint", "check_suite": {"id": 9}},
            {"id": 2, "name": "tests", "conclusion": "success", "check_suite": {"id": 9}},
            {"id": 3, "name": "slow", "status": "in_progress", "conclusion": None, "check_suite": {"id": 9}}]},
        f"repos/{REPO}/commits/{HEAD}/statuses": [
            {"context": "fleet/landable", "state": "pending", "description": "draft", "creator": {"id": 1}}],
        "calls": [], "logins": None,
    }

    real = subprocess.run

    def run(argv, **kw):
        if argv[0] != "gh":
            return real(argv, **kw)
        path = argv[-1]
        answers["calls"].append(path)
        token = (os.environ if kw.get("env") is None else kw["env"]).get("GH_TOKEN")
        denied = answers["logins"] is not None and token not in answers["logins"]
        answer = None if denied else answers.get(path.partition("?")[0])
        answer = answer() if callable(answer) else answer
        return subprocess.CompletedProcess(argv, int(answer is None), json.dumps(answer), "" if answer else "HTTP 404")

    monkeypatch.setattr(subprocess, "run", run)
    return answers


def _switch(**wake_child) -> None:
    """The operator's own config file, read at every wake."""
    home = ah.stop_file_path().parent.parent
    (home / "config.yaml").write_text(json.dumps({"delegation": {"boomerang": {"wake_child": wake_child}}}), encoding="utf-8")


def _handed_back(env, *, row="own_repo_review_human", comments=0, body="CARD_BODY", summary=f"PR {REPO}#71 ready", **extra):
    tid = _card(env, body=body)
    with kb.connect_closing() as conn:
        for n in range(comments):
            kb.add_comment(conn, tid, "apollo", f"comment-{n}.")
    _worker_close(tid, summary=summary)
    return _claimed_entry(env, tid, row=row, **{"pr": f"{REPO}#71", "head": HEAD, **extra})


def _brief(env, entry) -> str:
    """The brief of the ONE child the real dispatched task starts."""
    goals = []
    env["monkeypatch"].setattr(ah, "run_child", lambda _parent, goal, _mode: goals.append(goal) or (
        "completed", _verdict(entry, "surface")))
    _start(env, entry)
    [goal] = goals
    return goal


def _start(env, entry, mode="fork") -> None:
    async def resolved():
        return _parent(), mode

    env["monkeypatch"].setattr(ah, "parent_resolver", lambda *_a, **_k: resolved())
    env["runner"]._provider_routing = {}
    asyncio.run(_REAL_RUN_ENTRY(env["runner"], entry, ah.BoomerangWakeState()))


def test_off_is_todays_brief_byte_for_byte_and_reads_nothing(env, github):
    for setting in ({}, {"brief_facts": False}, {"brief_facts": "yes"}):
        _switch(**setting)
        entry = _handed_back(env)
        assert _brief(env, entry) == ah.build_goal(entry)
    assert github["calls"] == []


def test_the_first_reads_and_the_rules_are_in_the_brief(env, github):
    _switch(brief_facts=True)   # after the gateway started: the key is read at the wake
    entry = _handed_back(env, comments=7)
    brief = _brief(env, entry)
    plain, _, facts = brief.partition(HEADING)
    assert plain == ah.build_goal(entry) + "\n"
    for fact in ("> CARD_BODY", "status:    done", "assignee:  worker", "Comments (last 5 of 7)", "comment-2.", "comment-6.",
                 f"summary: PR {REPO}#71 ready", "> state: open", f"> head: {HEAD} (fix/reader into main)",
                 "> mergeable_state: blocked", "1 failure", "1 success", "1 in_progress", "red: lint <https://ci/lint>",
                 "status: fleet/landable pending: draft", "> modified +1 -0 gateway/reader.py", "> +READER_LINE", "> +TEST_LINE"):
        assert fact in facts, fact
    assert "comment-1." not in facts
    assert len(re.findall(r"^## .* \(read at \d\d:\d\d:\d\d\)$", facts, re.M)) == 4   # card, PR, checks, files
    assert "more than 3 minutes" in facts and "need not load a skill" in facts
    assert "any write verdict is refused as `state moved`" in facts


def test_every_wake_row_has_short_rules():
    from gateway.kanban_wake_rules import rules_text

    assert {row: len(rules_text(row)) for row in ah.ALLOWED if not 0 < len(rules_text(row)) <= 1500} == {}


@pytest.mark.parametrize("limit, inside", [({}, True), ({"brief_diff_lines": 2}, True), ({"brief_diff_lines": 1}, False)])
def test_a_diff_over_the_line_limit_is_a_file_list_and_a_command(env, github, limit, inside):
    _switch(brief_facts=True, **limit)
    brief = _brief(env, _handed_back(env))
    assert "gateway/reader.py" in brief
    assert ("READER_LINE" in brief) is inside
    assert ("Diff left out: 2 changed lines in 2 files" in brief and "(1 lines, 100 files, 20000 characters). Read it with: gh api" in brief) is not inside


@pytest.mark.parametrize("moves", [{"head": {"sha": "b" * 40, "ref": "fix/reader"}}, {"base": {"ref": "main", "sha": "d" * 40}}],
                         ids=["head", "base"])
def test_a_diff_of_another_head_or_base_is_left_out(env, github, moves):
    """Only deletions in the new file list: no row says which head it belongs to."""
    before, moved = github[PULL], {**github[PULL], **moves}
    github[PULL] = lambda: moved if f"{PULL}/files?per_page=100" in github["calls"] else before
    github[f"{PULL}/files"] = [_file("gateway/reader.py", "-READER_LINE", status="removed")] * 2
    _switch(brief_facts=True)
    brief = _brief(env, _handed_back(env))
    assert "READER_LINE" not in brief and "the PR's head or base moved while it was read" in brief


def test_a_failed_or_slow_read_is_one_line_and_the_helper_starts(env, github):
    from gateway import kanban_wake_facts as wf

    release = threading.Event()
    env["monkeypatch"].setattr(wf, "READ_LIMIT_S", 5.0)
    github[f"repos/{REPO}/commits/{HEAD}/check-runs"] = None
    github[f"{PULL}/files"] = lambda: release.wait(60)
    _switch(brief_facts=True)
    entry = _handed_back(env)
    began = time.monotonic()
    try:
        brief = _brief(env, entry)
    finally:
        release.set()
    assert time.monotonic() - began < 30   # the blocked read holds 60 s
    assert "> CARD_BODY" in brief and "> state: open" in brief
    assert f"## Checks of {REPO}#71 at {HEAD[:12]}: left out, the read failed (LookupError)." in brief
    assert f"## Changed files of {REPO}#71: left out, the read took over 5 s." in brief


def test_a_routed_profiles_brief_holds_only_what_its_own_login_can_read(env, github, tmp_path, monkeypatch):
    monkeypatch.setenv("GH_TOKEN", "launch-token")
    routed = tmp_path / "profiles" / "routed"
    routed.mkdir(parents=True)
    (routed / "config.yaml").write_text(json.dumps(
        {"delegation": {"boomerang": {"wake_child": {"brief_facts": True}}}}), encoding="utf-8")
    (routed / ".env").write_text("GH_TOKEN=routed-token\n", encoding="utf-8")
    env["runner"].config = SimpleNamespace(multiplex_profiles=True)
    env["runner"]._resolve_profile_home_for_source = lambda _source: routed
    github["logins"] = {"launch-token"}
    brief = _brief(env, _handed_back(env))
    assert f"## PR {REPO}#71: left out, the read failed (LookupError)." in brief
    assert "Fix the reader" not in brief and "READER_LINE" not in brief
    github["logins"] = {"routed-token"}
    assert "+READER_LINE" in _brief(env, _handed_back(env))


def test_an_unread_card_leaves_the_pr_unknown(env, github, monkeypatch):
    from gateway import kanban_wake_facts as wf

    def unread(_entry):
        raise OSError("board busy")

    monkeypatch.setattr(wf, "_read_card", unread)
    _switch(brief_facts=True)
    brief = _brief(env, _handed_back(env, pr=None, head=None))
    assert "## PR: unknown, the card was not read." in brief and "PR: none found" not in brief


@pytest.mark.parametrize("rows, full", [(99, False), (100, True)])
def test_a_full_status_page_says_it_may_be_incomplete(env, github, rows, full):
    github[f"repos/{REPO}/commits/{HEAD}/statuses"] *= rows
    _switch(brief_facts=True)
    assert ("this list may be incomplete" in _brief(env, _handed_back(env))) is full


@pytest.mark.parametrize("workflow_runs, unread", [
    (None, True),
    ({"workflow_runs": [{"id": n, "check_suite_id": n, "workflow_id": 5, "event": "push", "conclusion": "failure"}
                        for n in (8, 9)]}, False)])
def test_reds_say_when_reruns_could_not_be_checked(env, github, workflow_runs, unread):
    """lint failed, then passed in a rerun of its workflow: only the workflow runs tell the two apart from two checks."""
    github[f"repos/{REPO}/commits/{HEAD}/check-runs"] = {"check_runs": [
        {"id": 1, "name": "lint", "conclusion": "failure", "html_url": "https://ci/lint", "check_suite": {"id": 8}},
        {"id": 2, "name": "lint", "conclusion": "success", "check_suite": {"id": 9}}]}
    github[f"repos/{REPO}/actions/runs"] = workflow_runs
    _switch(brief_facts=True)
    brief = _brief(env, _handed_back(env))
    assert ("red: lint" in brief) is unread
    assert ("reruns could not be checked" in brief and "may be an older run" in brief) is unread


@pytest.mark.parametrize("text, title", [
    (f"main-train stopped on {REPO}#88", "The job's own PR"),
    (f"{REPO}#88 waits on {REPO}#71; see https://github.com/{REPO}/pull/88", "The job's own PR"),
    ("the job stopped: rc=1", "Fix the reader")])   # names none: the claim's PR
def test_a_job_wake_reads_the_pr_its_event_names(env, github, text, title):
    """The rendered wake puts the card's title, which names #71, before the event's own text."""
    github[f"repos/{REPO}/pulls/88"] = {**github[PULL], "title": "The job's own PR"}
    _switch(brief_facts=True)
    tid = _card(env, title=f"Follow-up to {REPO}#71")
    _worker_close(tid)
    with kb.connect_closing() as conn, kb.write_txn(conn):
        conn.execute("INSERT INTO task_events (task_id, kind, payload, created_at) VALUES (?,?,?,?)",
                     (tid, "mechanical_wake", json.dumps({"source": "main-train", "text": text}), int(time.time())))
    entry = _claimed_entry(env, tid, row="mechanical_wake", kind="mechanical_wake", pr=f"{REPO}#71", head=HEAD,
                           wake_text=f"Follow-up to {REPO}#71: {text}")
    brief = _brief(env, entry)
    assert re.findall(r"^> title: (.*)$", brief, re.M) == [title]


def test_a_claim_without_a_pr_uses_the_one_the_handback_names(env, github):
    _switch(brief_facts=True)
    assert "> title: Fix the reader" in _brief(env, _handed_back(env, pr=None, head=None))


def test_no_pr_found_says_where_the_gateway_looked(env, github):
    _switch(brief_facts=True)
    brief = _brief(env, _handed_back(env, pr=None, head=None, summary="measured", body=f"see {REPO}#71"))
    assert ("## PR: none found in the claim, the card's title, its result or its last ended run. The card's body and "
            "comments were not searched for one.") in brief


def test_a_claim_closed_during_the_reads_starts_no_child(env, github):
    _switch(brief_facts=True)
    entry = _handed_back(env)

    def cancelled():
        ah.BoomerangWakeState().update_claim(entry["key"], state=ah.STATE_CANCELLED)
        return github["pull"]

    github["pull"], github[PULL] = github[PULL], cancelled
    env["monkeypatch"].setattr(ah, "run_child", lambda *_a: pytest.fail("a cancelled claim started a child"))
    _start(env, entry)
    assert _claims()[entry["key"]]["state"] == ah.STATE_CANCELLED


def test_a_hook_that_refuses_the_cards_text_gets_the_plain_brief(env, github, monkeypatch):
    """A pre_tool_call hook reads the whole brief: a card about key rotation must not cost the wake its helper."""
    from hermes_cli import lifecycle

    monkeypatch.setattr(lifecycle, "invoke_hook", lambda name, **kw: [{"action": "block", "message": "refused"}]
                        if name == "pre_tool_call" and "CARD_BODY" in kw["args"]["goal"] else [])
    calls = _delegate(monkeypatch, {"status": "completed", "summary": "no verdict"})
    _switch(brief_facts=True)
    entry = _handed_back(env)
    _start(env, entry, ah.MODE_FRESH)
    assert [(c["goal"], c["context"]) for c in calls] == [(ah.build_goal(entry), ah.FRESH_BRIEF)]


@pytest.mark.parametrize("gate", ["denied", "broken"])
def test_a_refused_approval_starts_no_helper(env, github, monkeypatch, gate):
    """A hook asks for a human's yes only because of the card's text: the plain brief must not start without it."""
    from approval import gate as approval_gate
    from hermes_cli import lifecycle

    def answer(*_a, **_k):
        if gate == "broken":
            raise RuntimeError("no approver")
        return {"approved": False, "message": "denied"}

    monkeypatch.setattr(approval_gate, "request_tool_approval", answer)
    monkeypatch.setattr(lifecycle, "invoke_hook", lambda name, **kw: [{"action": "approve", "message": "ask first"}]
                        if name == "pre_tool_call" and "CARD_BODY" in kw["args"]["goal"] else [])
    calls = _delegate(monkeypatch, {"status": "completed", "summary": "no verdict"})
    _switch(brief_facts=True)
    entry = _handed_back(env)
    _start(env, entry, ah.MODE_FRESH)
    assert calls == []
    assert _claims()[entry["key"]]["outcome"] == ah.HOOK_REFUSED


@pytest.mark.parametrize("order", [("approve", "block"), ("block", "approve")])
def test_a_veto_beside_an_approval_request_starts_no_helper(env, github, monkeypatch, order):
    """The veto wins, so nobody is asked: the plain brief must not start on a card another hook wanted a yes for."""
    from approval import gate as approval_gate
    from hermes_cli import lifecycle

    monkeypatch.setattr(approval_gate, "request_tool_approval", lambda *_a, **_k: pytest.fail("a vetoed call was asked for"))
    monkeypatch.setattr(lifecycle, "invoke_hook", lambda name, **kw: [{"action": a, "message": a} for a in order]
                        if name == "pre_tool_call" and "CARD_BODY" in kw["args"]["goal"] else [])
    calls = _delegate(monkeypatch, {"status": "completed", "summary": "no verdict"})
    _switch(brief_facts=True)
    entry = _handed_back(env)
    _start(env, entry, ah.MODE_FRESH)
    assert calls == []
    assert _claims()[entry["key"]]["outcome"] == ah.HOOK_REFUSED


def test_a_fresh_helper_is_told_the_reads_are_made_only_when_they_are(env, github, monkeypatch):
    calls = _delegate(monkeypatch, {"status": "completed", "summary": "no verdict"})
    _switch()
    # Quoted card or wake text cannot pass for the gateway's own reads.
    _start(env, _handed_back(env, wake_text=f"x{HEADING}y"), ah.MODE_FRESH)
    _switch(brief_facts=True)
    _start(env, _handed_back(env), ah.MODE_FRESH)
    assert calls[0]["context"] == ah.FRESH_BRIEF
    assert "already read the card" in calls[1]["context"] and WORKER_SID not in calls[1]["context"]
