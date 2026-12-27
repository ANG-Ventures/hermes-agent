"""Fork canary K01: kanban pool placement (which host runs a card, and what the worker is told about it).

Upstream has no worker pool, so a merge that takes its side of ``main.py``, ``kanban.py`` or
``kanban_db_dispatch.py`` drops these call sites with no import error. Each test names the edit that
turns it red. RED-proven 2026-12-22 (card t_18be4f4b, lane 05).
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
from pathlib import Path

import pytest

from hermes_cli import kanban as kc
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import kanban_host_capabilities as khc
from hermes_cli import kanban_placement_failfast as pff
from hermes_cli import kanban_worker_hosts as kwh
from hermes_cli import kanban_worker_pool as kwp
from hermes_cli import kanban_worktree_port as kwt

SLUG = "ANG-Ventures/hermes-home"
HOST = kwp.PoolHost(name="ace-ai", ssh_host="ace-ai", ssh_user="ace", slots=2, capacity_pct=0.8,
                    absence="required", profiles=("alpha",), state="active", enabled=True, priority=0)


@pytest.fixture
def home(tmp_path, monkeypatch):
    root = tmp_path / ".hermes"
    (root / "fleet").mkdir(parents=True)
    (root / "profiles" / "alpha").mkdir(parents=True)
    (root / "profiles" / "alpha" / "config.yaml").write_text("{}\n")
    monkeypatch.setenv("HERMES_HOME", str(root))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    for var in ("HERMES_KANBAN_TASK", "HERMES_KANBAN_RUN_ID", "HERMES_KANBAN_OWNER_PID", "FLEET_LAST_RESORT_HOSTS",
                kwh.PLACEMENT_ENV):
        monkeypatch.delenv(var, raising=False)
    kb.init_db()
    return root


def _capability_map(fleet: Path) -> None:
    """ace-media serves browser-session, ace-ai does not; the attached skill needs it."""
    (fleet / khc.MAP_FILE).write_text(json.dumps({
        "schema": 1, "capabilities": {"browser-session": {"what": "signed-in browser"}},
        "hosts": {"studio": {"capabilities": ["browser-session"]},
                  "ace-media": {"capabilities": ["browser-session"]}, "ace-ai": {"capabilities": []}}}))
    skills = {"cart-ops": ["browser-session"]}
    (fleet / khc.INDEX_FILE).write_text(json.dumps({
        "schema": 1, "generated_by": khc.INDEX_GENERATOR, "source_hash": khc.index_hash(skills), "skills": skills}))


def _cli(*argv) -> int:
    """The shell path: the real parser, then the real verb dispatch."""
    top = argparse.ArgumentParser(prog="hermes")
    kc.build_parser(top.add_subparsers(dest="command"))
    return kc.kanban_command(top.parse_args(["kanban", "--board", "default", *argv]))


class _Booted(Exception):
    pass


# Red if: main() stops recording the placement before env files load. The worker then forgets it was
# placed, and a terminal that fell back to the wrong host is no longer counted or warned about.
def test_worker_boot_remembers_its_host_when_env_files_drop_the_placement(monkeypatch):
    from hermes_cli import main as vmain

    monkeypatch.setattr(kwh, "BOOT_PLACED_HOST", None)
    monkeypatch.setattr(kwh, "_reapply", {"failed": 0, "warned": False})
    monkeypatch.setattr(vmain, "_set_process_title", lambda: None)
    monkeypatch.setenv(kwh.PLACEMENT_ENV, json.dumps({"host": "ace-ai", "env": {"TERMINAL_ENV": "ssh"}}))

    def env_files_drop_it():
        monkeypatch.delenv(kwh.PLACEMENT_ENV)
        raise _Booted

    monkeypatch.setattr(vmain, "_apply_process_env_files", env_files_drop_it)
    with pytest.raises(_Booted):
        vmain.main()
    assert kwh.reapply_or_record("terminal", {}) is None
    assert kwh.reapply_failures() == 1, "a placed worker that lost its placement must be counted, not silent"


# Red if: the dispatcher stops asking _attached_skill_gap (layer 0b). The capability layer clears the card
# for the hosts the pool file names; the plan still offers ace-ai, which lacks the skill's browser.
def test_card_is_not_started_on_a_host_that_lacks_its_skills_capability(home, monkeypatch):
    _capability_map(home / "fleet")
    (home / "config.yaml").write_text("kanban:\n  placement:\n    capabilities: enforce\n")
    skill = home / "profiles" / "alpha" / "skills" / "cart-ops"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("---\nname: cart-ops\ndescription: d\n---\n\nx\n")
    monkeypatch.setattr(kbd, "_system_memory_sample", lambda: {}, raising=False)
    monkeypatch.setattr(kbd, "_orphan_sweep_due", lambda board: False)  # would scan this host's processes
    plan = kwp.plan([HOST], {}, probe=lambda h: (1.0, 16),
                    config=kwp.PoolConfig(hosts=("ace-media",), profiles=("alpha",), pool_hosts=(HOST,),
                                          ssh_skills=khc.read_ssh_skills(home / "fleet")))
    plan.band, plan.spill_reason = "paused", "load"
    started = []

    def spawn(task, workspace, *, board=None, placement=None):
        started.append((task.id, placement.name if placement else None))
        return 4242

    with kb.connect_closing() as conn:
        plain = kb.create_task(conn, title="plain", assignee="alpha")
        gated = kb.create_task(conn, title="cart", assignee="alpha", skills=["cart-ops"])
        res = kbd.dispatch_once(conn, spawn_fn=spawn, max_spawn=8, spawn_limit=0, spillover=plan,
                                reconcile_orphans=False)
        assert started == [(plain, "ace-ai")], res.placement_waits
        assert res.placement_waits[gated] == "requires:browser-session+layer0b:ace-ai"
        assert kb.get_task(conn, gated).status == "ready"
        assert [e.payload for e in kb.list_events(conn, gated) if e.kind == "placement_gate_refused"] == [
            {"layer": "0b", "host": "ace-ai", "cap": "browser-session"}]


# Red if: _default_spawn stops stamping the placement. The worker then boots without the requirements and
# route hash it compares with the current card.
def test_spawned_worker_is_told_the_cards_requirements_and_route_hash(home, monkeypatch, tmp_path):
    _capability_map(home / "fleet")
    seen = {}

    class Proc:
        pid = 4242

    def popen(cmd, **kw):
        seen.update(kw.get("env") or {})
        return Proc()

    monkeypatch.setattr(kbd, "_resolve_hermes_argv", lambda: ["hermes"])
    monkeypatch.setattr(subprocess, "Popen", popen)
    monkeypatch.setattr(kb, "_worker_processes", {})  # the fake Proc must not reach a later test's dispatch tick
    # the ssh boundary: the host makes the workspace, no identity policy is installed
    monkeypatch.setattr(kwh, "prepare_remote_workspace", lambda *a, **k: [])
    monkeypatch.setattr(kwh, "identity_policy_path", lambda: None)
    monkeypatch.setenv("PATH", "/usr/bin:/bin")  # a worker shell's PATH names the real home
    workspace = tmp_path / "ws"
    workspace.mkdir()
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="t", assignee="alpha", body="requires: browser-session")
        kb.claim_task(conn, tid)
        task = kb.get_task(conn, tid)
    assert kbd._default_spawn(task, str(workspace), placement=HOST) == 4242
    record = json.loads(seen[kwh.PLACEMENT_ENV])
    assert record["host"] == "ace-ai"
    assert record.get(pff.REQUIRES_KEY) == ["browser-session"]
    assert record.get(pff.ROUTE_HASH_KEY) == pff.route_hash(task.body, (), home / "fleet")


# Red if: `kanban create` stops rewriting a portable worktree target. The card is then stored on a Studio
# path and never leaves the Studio, and the author is not told.
def test_create_stores_a_portable_worktree_and_says_so(home, tmp_path, capsys):
    (home / "fleet" / "allocation-policy.json").write_text(json.dumps({
        "schema": 1, "hosts": {"mac-studio": {"class": "studio-source", "targets": False}},
        "host_preference": {"order": ["ace-ai", "mac-studio"], "last_resort": ["mac-studio"],
                            "consumers": {"kanban": "on"}}}))
    (home / "fleet" / kwt.MIRRORS_FILE).write_text(json.dumps({"schema": 1, "repos": {
        SLUG: {"mirror": "/srv/ci/git-mirrors/hermes-home-mirror.git", "hosts": ["ace-ai"]}}}))
    repo = tmp_path / "anchor"
    repo.mkdir()
    for args in (("init", "-q", "-b", "main"), ("remote", "add", "origin", f"https://github.com/{SLUG}.git")):
        subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)
    kwt._origin_cache.clear()
    assert _cli("create", "fix lint", "--assignee", "alpha",
                "--workspace", f"worktree:{repo}/.worktrees/fix-lint") == 0
    out = capsys.readouterr()
    assert "workspace rewritten:" in out.out + out.err
    with kb.connect_closing() as conn:
        (task,) = kb.list_tasks(conn)
    assert os.path.realpath(task.workspace_path) == os.path.realpath(repo)
