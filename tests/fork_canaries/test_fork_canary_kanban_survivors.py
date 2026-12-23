"""Fork canary K05: a card's work is captured before its workspace goes, and a false "landed" is refused.

Drives the shell verbs through the real parser. A merge that takes upstream's ``kanban_parser.py`` /
``kanban_ops.py`` drops the arguments or the sweep behind them. RED-proven 2026-12-22 (card t_18be4f4b, lane 05).
"""
from __future__ import annotations

import argparse
import json
import subprocess
import tarfile
from pathlib import Path

import pytest

from hermes_cli import kanban as kc
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_workspace as kbw
from hermes_cli import kanban_open_pr as op
from hermes_cli import kanban_supersede_content as sc
from hermes_cli import kanban_survivor as ks

PR_URL = "https://github.com/ANG-Ventures/hermes-home/pull/4736"
SHA = "4b3026560f3d04a657c87b2d5cdffda87b1fd179"


@pytest.fixture
def home(tmp_path, monkeypatch):
    root = tmp_path / "home"
    root.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(root))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    for var in ("HERMES_KANBAN_TASK", "HERMES_KANBAN_RUN_ID", "HERMES_KANBAN_OWNER_PID"):
        monkeypatch.delenv(var, raising=False)
    kb.init_db()
    return root


def _cli(*argv) -> int:
    """The shell path: the real parser, then the real verb dispatch."""
    top = argparse.ArgumentParser(prog="hermes")
    kc.build_parser(top.add_subparsers(dest="command"))
    return kc.kanban_command(top.parse_args(["kanban", "--board", "default", *argv]))


# Red if: _cmd_complete stops handling SupersededContentError as a refusal of THIS card: the operator gets a
# bare "kanban: ..." error, not which card was not completed.
def test_complete_refuses_a_superseder_that_lacks_the_prs_content(home, monkeypatch, capsys):
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)  # the sha oracle is consulted only outside pytest
    monkeypatch.setattr(op, "_default_query", lambda: (lambda repo, n: {"state": "CLOSED"}))
    monkeypatch.setattr(op, "sha_on_default", lambda repo, sha: True)
    monkeypatch.setattr(op, "_default_close_record", lambda: None)
    monkeypatch.setattr(sc, "default_content_check", lambda: (
        lambda repo, number, sha: {"sha": SHA, "default": "main", "differs": ["skills/cad-part/SKILL.md"]}))
    from hermes_cli import kanban_superseded_open as so
    monkeypatch.setattr(so, "pr_thread", lambda repo, n: None)
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="carve", assignee="worker")
        run = kb.claim_task(conn, tid).current_run_id
        kb.merge_run_metadata(conn, run, {"pr_url": PR_URL, "changed_files": ["SKILL.md"]})
    monkeypatch.setenv("HERMES_KANBAN_TASK", tid)
    monkeypatch.setenv("HERMES_KANBAN_RUN_ID", str(run))
    assert _cli("complete", tid, "--superseded-by", SHA, "--summary", "landed elsewhere") == 1
    err = capsys.readouterr().err
    assert f"cannot complete {tid}: " in err and "skills/cad-part/SKILL.md" in err
    with kb.connect_closing() as conn:
        assert kb.get_task(conn, tid).status == "running"


# Red if: _cmd_reclaim_workspaces stops running the sweep, _reclaim_setup stops adding its arguments, or the
# saved archive does not hold the file the sweep deleted.
def test_reclaim_workspaces_captures_the_tree_before_deleting_it(home, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(ks, "_temporary_roots", lambda: [tmp_path / "temporary"])
    monkeypatch.setattr(kb, "_process_cwd_within", lambda path: False)
    with kb.connect_closing() as conn:
        follow = kb.create_task(conn, title="follow-up")
        tid = kb.create_task(conn, title="scratch card")
        ws = kbw.resolve_workspace(kb.get_task(conn, tid))
        kbw.set_workspace_path(conn, tid, ws)
        (ws / "evidence.md").write_text("the only copy\n")
        assert kb.complete_task(conn, tid, summary="closed", survivor_none=True,
                                survivor_reason=f"evidence only; follow-up {follow}")
    assert _cli("reclaim-workspaces", "--min-age-days", "0", "--limit", "5", "--json") == 0
    rows = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [(r["card"], r["outcome"]) for r in rows[:-1]] == [(tid, "would-reclaim")]
    assert (ws / "evidence.md").is_file(), "the default is a dry run"

    kb.operator_token_path().parent.mkdir(parents=True, exist_ok=True)
    kb.operator_token_path().write_text("op\n", encoding="utf-8")
    monkeypatch.setenv(kb.OPERATOR_TOKEN_ENV, "op")
    assert _cli("reclaim-workspaces", "--apply", "--min-age-days", "0") == 0
    assert "reclaimed 1" in capsys.readouterr().out
    assert not ws.exists()
    with kb.connect_closing() as conn:
        (saved,) = [a for a in kb.list_attachments(conn, tid)
                    if a.filename.startswith(f"workspace-reclaim-{tid}-") and a.filename.endswith(".tar.gz")]
    with tarfile.open(saved.stored_path, mode="r:gz") as tar:
        assert "evidence.md" in tar.getnames(), "the tree was deleted and its only copy was not saved"
        assert tar.extractfile("evidence.md").read() == b"the only copy\n"
