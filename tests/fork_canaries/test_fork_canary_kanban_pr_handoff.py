"""Fork canary K06: PR handoff gates as the caller sees them.

Upstream has no PR gates. Losing one of these call sites leaves the verb working and the answer wrong. The
timed-out handback consumer is already covered by ``tests/hermes_cli/test_kanban_timeout_handback.py`` and
``kanban clone``'s arguments by ``tests/hermes_cli/test_kanban_clone.py``. RED-proven 2026-12-22
(card t_18be4f4b, lane 05).
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import subprocess
import time
from pathlib import Path

import pytest

from hermes_cli import kanban as kc
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_notify as kbn
from hermes_cli import kanban_handback_head as hh
from hermes_cli import kanban_open_pr as op

REPO = "ANG-Ventures/hermes-home"
OLD = "3e355903fe7c979c7189bf8fa13b6e6658609e95"
HEAD = "49c80152d5b41ef35acfc7e39070536a2651ee95"


@pytest.fixture
def home(tmp_path, monkeypatch):
    root = tmp_path / ".hermes"
    root.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(root))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    for var in ("HERMES_KANBAN_TASK", "HERMES_KANBAN_RUN_ID", "HERMES_KANBAN_OWNER_PID"):
        monkeypatch.delenv(var, raising=False)
    kb.init_db()
    return root


@pytest.fixture
def fake_gh(tmp_path, monkeypatch):
    """A ``gh`` on PATH that answers PR 7 with the JSON in the returned file: GitHub is the only stub."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    answer = tmp_path / "pr.json"
    gh = bindir / "gh"
    gh.write_text(f'#!/bin/sh\ncase "$*" in *"repos/{REPO}/pulls/7"*) cat "{answer}";; *) exit 1;; esac\n')
    gh.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    return answer


def _cli(*argv) -> int:
    """The shell path: the real parser, then the real verb dispatch."""
    top = argparse.ArgumentParser(prog="hermes")
    kc.build_parser(top.add_subparsers(dest="command"))
    return kc.kanban_command(top.parse_args(["kanban", "--board", "default", *argv]))


# Red if: _cmd_complete / _cmd_request_review stop handling StaleHandbackHeadError as a refusal of THIS card.
@pytest.mark.parametrize("verb, refused", [("complete", "cannot complete"),
                                           ("request-review", "cannot request review for")],
                         ids=["complete", "request-review"])
def test_handoff_citing_an_old_head_is_refused_by_name(home, monkeypatch, capsys, verb, refused):
    monkeypatch.setattr(hh, "_CACHE", {})
    monkeypatch.setattr(hh, "_default_reader", lambda: (
        lambda repo, number: {"state": "open", "head": HEAD, "commits": [OLD, HEAD]}))
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="slice", assignee="builder")
        run = kb.claim_task(conn, tid).current_run_id
    monkeypatch.setenv("HERMES_KANBAN_TASK", tid)
    monkeypatch.setenv("HERMES_KANBAN_RUN_ID", str(run))
    assert _cli(verb, tid, "--summary", f"{REPO}#7 head {OLD[:8]}: CI green") == 1
    err = capsys.readouterr().err
    assert f"{refused} {tid}: handback cites {OLD[:8]}, PR head is {HEAD[:12]}" in err
    with kb.connect_closing() as conn:
        assert kb.get_task(conn, tid).status == "running"


def _git(cwd, *args):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args], cwd=cwd,
                   check=True, capture_output=True)


# Red if: _base_check_setup stops adding the arguments, or kanban_command stops routing base-check.
def test_base_check_verb_fails_a_branch_far_behind_trunk(home, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)  # a user's commit.gpgsign would fail the fixture commits
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "base")
    _git(repo, "branch", "work")
    for n in range(3):
        _git(repo, "commit", "-q", "--allow-empty", "-m", f"trunk {n}")
    _git(repo, "checkout", "-q", "work")
    (repo / "mine.txt").write_text("x\n")
    _git(repo, "add", "mine.txt")
    _git(repo, "commit", "-q", "-m", "work")
    base = ("base-check", str(repo), "--base", "main", "--no-fetch", "--json")
    assert _cli(*base, "--max-behind", "10") == 0
    (report,) = json.loads(capsys.readouterr().out)
    assert report["ok"] is True and report["behind"] == 3
    assert _cli(*base, "--max-behind", "2") == 1
    assert json.loads(capsys.readouterr().out)[0]["ok"] is False


# Red if: the kanban_link tool stops returning the gate sentence: the model cannot tell "waits for the
# merge" from "waits for the card to close".
def test_link_tool_tells_the_model_what_the_edge_waits_for(home):
    from tools import kanban_tools as kt

    with kb.connect_closing() as conn:
        parent, child = (kb.create_task(conn, title=t, assignee="builder") for t in ("parent", "child"))
    out = json.loads(kt._handle_link({"parent_id": parent, "child_id": child, "kind": "after-merge"}))
    assert out["ok"] is True and out["kind"] == "after-merge"
    assert out["gate"] == (f"{child} will not start until {parent}'s PR is MERGED "
                           f"(or {parent} is DONE with no PR recorded)")


# Red if: `home-lint --open-prs` stops looking up PRs (it would report homeless cards, or nothing).
def test_home_lint_names_a_done_card_whose_pr_is_still_open(home, fake_gh, capsys):
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="shipped?", assignee="builder")
        assert kb.complete_task(conn, tid, summary=f"https://github.com/{REPO}/pull/7 is up")
    fake_gh.write_text(json.dumps({"state": "open"}))
    assert _cli("home-lint", "--open-prs", "--json") == 1
    (hit,) = json.loads(capsys.readouterr().out)["done_with_open_pr"]
    assert (hit["id"], hit["open_prs"]) == (tid, [f"{REPO}#7"])
    fake_gh.write_text(json.dumps({"state": "closed", "merged_at": "2026-12-22T00:00:00Z"}))
    assert _cli("home-lint", "--open-prs") == 0


class _Adapter:
    def __init__(self):
        self.sent = []

    async def send(self, chat_id, text, metadata=None):
        self.sent.append(text)

    async def handle_message(self, event):
        event._gateway_accepted = True


# Red if: the notifier's collect step stops asking kanban_open_pr for the PR state: a send-back on a MERGED
# PR is posted to the chat as a block.
def test_notifier_reads_pr_state_so_a_merged_card_is_not_posted_as_a_block(home, fake_gh, monkeypatch):
    from gateway.config import Platform
    from gateway.run import GatewayRunner

    fake_gh.write_text(json.dumps({"state": "closed", "merged_at": "2026-12-22T00:00:00Z", "head": {"sha": HEAD}}))
    # kanban_open_pr has no default oracle inside pytest; give it back the real gh-backed one.
    monkeypatch.setattr(op, "_default_query", lambda: op.query_pr_state)
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="guard", assignee="builder")
        kbn.add_notify_sub(conn, task_id=tid, platform="telegram", chat_id="chat-1", chat_type="group",
                           delivery_mode="notify")
        conn.execute("INSERT INTO task_runs (task_id, profile, status, outcome, metadata, started_at) "
                     "VALUES (?, 'builder', 'done', 'review_requested', ?, ?)",
                     (tid, json.dumps({"own_prs": [f"{REPO}#7"]}), int(time.time()) - 600))
        kb._append_event(conn, tid, "changes_requested", {
            "reason": "p99 under 200ms for one hour", "reviewer": "human:apollo", "implementer": "builder",
            "status": "ready"})
        conn.commit()
    adapter = _Adapter()
    runner = GatewayRunner.__new__(GatewayRunner)
    runner._running = True
    runner.adapters = {Platform.TELEGRAM: adapter}
    runner._kanban_sub_fail_counts = {}
    runner._kanban_dispatcher_lock_handle = object()
    runner._active_profile_name = lambda: "default"
    real_sleep = asyncio.sleep

    async def one_tick(delay):
        if delay != 5:
            runner._running = False
        await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", one_tick)
    asyncio.run(runner._kanban_notifier_watcher(interval=1))
    (text,) = adapter.sent
    assert f"Kanban {tid} landed" in text and "p99 under 200ms" in text
    assert "requested changes" not in text and "BLOCK" not in text
