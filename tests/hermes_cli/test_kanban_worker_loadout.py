"""``loadout: closed`` on a card: the worker starts with the short contract and three toolsets, or as every worker does."""
from __future__ import annotations

import subprocess

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_dispatch as kbd

PROFILE = """
platform_toolsets:
  cli: [clarify, code_execution, file, memory, skills, terminal, web]
"""


@pytest.fixture
def spawned(monkeypatch, tmp_path):
    """``spawned(body, ...)`` -> (skills, toolsets) of the argv the dispatcher starts for a card with that body."""
    root = tmp_path / ".hermes"
    profile = root / "profiles" / "elias"
    for name in ("kanban-worker", "kanban-worker-closed", "own"):
        skill = profile / "skills" / name / "SKILL.md"
        skill.parent.mkdir(parents=True)
        skill.write_text(f"---\nname: {name}\ndescription: d\n---\nx\n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_HOME", str(root))
    monkeypatch.setattr(kbd, "_resolve_hermes_argv", lambda: ["hermes"])
    calls = []

    class Proc:
        pid = 4242

    monkeypatch.setattr(subprocess, "Popen", lambda cmd, *a, **k: calls.append(list(cmd)) or Proc())

    def spawn(body, *, root_cfg="", profile_cfg=PROFILE, skills=None, drop=None):
        root.joinpath("config.yaml").write_text(root_cfg, encoding="utf-8")
        profile.joinpath("config.yaml").write_text(profile_cfg, encoding="utf-8")
        if drop:
            (profile / "skills" / drop / "SKILL.md").unlink()
        (tmp_path / "ws").mkdir(exist_ok=True)
        kbd._default_spawn(kb.Task(
            id="t_00000001", title="t", body=body, assignee="elias", status="running", priority=0, created_by="test",
            created_at=1, started_at=None, completed_at=None, workspace_kind="dir", workspace_path=None,
            claim_lock="lock", claim_expires=None, tenant=None, current_run_id=7, skills=skills), str(tmp_path / "ws"))
        cmd = calls[-1]
        return ([cmd[i + 1] for i, a in enumerate(cmd) if a == "--skills"],
                set(cmd[cmd.index("--toolsets") + 1].split(",")))

    return spawn


CLOSED = {"code_execution", "file", "terminal"}


def test_the_line_swaps_the_worker_skill_and_keeps_three_toolsets(spawned):
    normal_skills, normal_tools = spawned("Fix it.")
    assert normal_skills == ["kanban-worker"] and normal_tools > CLOSED
    assert spawned("Repo: a/b\nloadout: closed\nFix it.") == (["kanban-worker-closed"], CLOSED)
    # the skills a card lists itself still load
    assert spawned("loadout: closed", skills=["own"]) == (["kanban-worker-closed", "own"], CLOSED)


@pytest.mark.parametrize("body, options", [
    ("loadout: closed", {"root_cfg": "kanban:\n  closed_loadout: false\n"}),       # the off switch
    ("loadout: closed", {"drop": "kanban-worker-closed"}),                          # never without a handback contract
    ("loadout: closed", {"profile_cfg": PROFILE + "skills:\n  disabled: [kanban-worker-closed]\n"}),    # refused by the CLI
    ("write `loadout: closed` on the card", {}),                                    # quoted, not asked for
    ("> loadout: closed", {}),
    ("loadout: closed-ish", {}),
])
def test_otherwise_the_start_is_the_normal_one(spawned, body, options):
    assert spawned(body, **options) == spawned("Fix it.")


def test_it_never_gives_a_toolset_the_profile_lacks(spawned):
    assert spawned("loadout: closed", profile_cfg="platform_toolsets:\n  cli: [file, web]\n")[1] == {"file"}


def test_a_host_loop_is_cut_down_only_with_a_skill_its_host_has(spawned, tmp_path):
    """The per-run home on a pool host holds the shared skill dirs the hosts mirror, not the profile's own ``skills/``."""
    asked = "loop: host\nloadout: closed\n"
    assert spawned(asked) == spawned("loop: host\n")
    shared = tmp_path / ".hermes" / "skills-shared" / "kanban" / "kanban-worker-closed" / "SKILL.md"
    shared.parent.mkdir(parents=True)
    shared.write_text("---\nname: kanban-worker-closed\ndescription: d\n---\nx\n", encoding="utf-8")
    mirrored = PROFILE + "skills:\n  external_dirs: [~/.hermes/skills-shared/kanban]\n"
    assert spawned(asked, profile_cfg=mirrored) == (["kanban-worker-closed"], CLOSED)


def test_a_host_loop_is_told_it_is_cut_down(spawned, monkeypatch, tmp_path):
    from hermes_cli.kanban_loop_stub import loop_env
    monkeypatch.setenv("HERMES_KANBAN_WORKSPACE", str(tmp_path))
    monkeypatch.setenv("HERMES_KANBAN_LOADOUT", "closed")
    assert loop_env(tmp_path / ".hermes" / "profiles" / "elias")[0]["HERMES_KANBAN_LOADOUT"] == "closed"
