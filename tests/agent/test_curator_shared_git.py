"""archive_skill refuses every shared skill and leaves the shared git tree alone.

The curator's shared-tree git contract (lock, precheck, snapshot manifest, crash recovery, explicit-pathspec
commits) and the shared rung it guarded (60 d -> <group>-aux, 120 d -> .archive) were removed on 2026-12-01
(Discord 1577551686237683752): the weekly tier sweep owns <group>-aux and there is no automatic archive.
These tests run against a REAL git repo in a temp HERMES_HOME with the fleet tier module and an open archive
gate planted, so the old code would have moved the skill.
"""

from __future__ import annotations

import importlib
import subprocess
import textwrap
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True,
    )


def _mk_big_skill(root: Path, group: str, name: str, kb: int = 140) -> Path:
    d = root / group / name
    d.mkdir(parents=True, exist_ok=True)
    filler = ("filler content line for the oversized skill body " * 20).strip()
    parts = [f"---\nname: {name}\ndescription: big\n---\n\nIntro.\n\n"]
    i = 0
    while sum(len(p) for p in parts) < kb * 1024:
        parts.append(f"## Section {i:03d}\n\n" + (filler + "\n") * 12 + "\n")
        i += 1
    (d / "SKILL.md").write_text("".join(parts), encoding="utf-8")
    return d


@pytest.fixture
def git_env(tmp_path, monkeypatch):
    """Temp HERMES_HOME that IS a real git repo with a skills-shared/ tree."""
    home = tmp_path / ".hermes"
    (home / "skills").mkdir(parents=True)
    shared = home / "skills-shared"
    (shared / "smart-home").mkdir(parents=True)
    (shared / "devops").mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)

    _git(home, "init", "-q")
    _git(home, "config", "user.email", "curator-test@example.com")
    _git(home, "config", "user.name", "Curator Test")

    big = _mk_big_skill(shared, "smart-home", "clanker-e2e")
    small = shared / "devops" / "cron-alert-discipline"
    small.mkdir(parents=True)
    (small / "SKILL.md").write_text(
        "---\nname: cron-alert-discipline\ndescription: small\n---\nsmall\n",
        encoding="utf-8",
    )

    (home / "config.yaml").write_text(textwrap.dedent(f"""\
        skills:
          external_dirs:
            - {shared / 'smart-home'}
            - {shared / 'devops'}
        curator:
          include_shared_dirs: true
          split_over_kb: 100
          consolidate: false
        """), encoding="utf-8")

    _git(home, "add", "-A")
    _git(home, "commit", "-q", "-m", "baseline")

    import agent.skill_utils as su
    importlib.reload(su)
    import agent.curator_shared as cs
    importlib.reload(cs)

    yield {"home": home, "shared": shared, "big": big, "small": small, "cs": cs}


_TIER_STUB = textwrap.dedent("""\
    DEFAULT_IDLE_DAYS = 60
    DEFAULT_ARCHIVE_DAYS = 120
    def load_last_used(usage_path, stats_path):
        return {}, {}
    """)


# scripts/skill-archive-gate.py contract: `--home H --json NAME...` -> {"ok", "skills": {name: {archivable,
# blockers}}}. The stub reads the blockers from <home>/gate-blockers.json (the real gate scans pointers/pins/manifests).
_GATE_STUB = textwrap.dedent("""\
    import argparse, json, os
    ap = argparse.ArgumentParser()
    ap.add_argument("--home"); ap.add_argument("--json", action="store_true"); ap.add_argument("names", nargs="+")
    a = ap.parse_args()
    try:
        bl = json.load(open(os.path.join(a.home, "gate-blockers.json")))
    except (OSError, ValueError):
        bl = {}
    with open(os.path.join(a.home, "gate-calls.log"), "a") as f:
        f.write(" ".join(a.names) + "\\n")
    print(json.dumps({"ok": True, "skills": {n: {"archivable": not bl.get(n), "blockers": bl.get(n, [])}
                                             for n in a.names}}))
    """)

def plant_fleet_tier(fleet_root: Path) -> None:
    lib = fleet_root / "scripts" / "lib"
    lib.mkdir(parents=True, exist_ok=True)
    (lib / "skill_tier.py").write_text(_TIER_STUB, encoding="utf-8")
    (fleet_root / "scripts" / "skill-archive-gate.py").write_text(_GATE_STUB, encoding="utf-8")


def _record(days_idle: int) -> dict:
    ts = (datetime.now(timezone.utc) - timedelta(days=days_idle)).isoformat()
    return {"created_by": "agent", "created_at": ts, "last_used_at": ts, "use_count": 1}


@pytest.fixture
def tier_env(git_env):
    plant_fleet_tier(git_env["home"])
    _git(git_env["home"], "add", "-A")
    _git(git_env["home"], "commit", "-q", "-m", "fleet tier + mover")
    return git_env


class TestArchiveSkillRefusesShared:
    @pytest.mark.live_system_guard_bypass
    @pytest.mark.parametrize("days", [31, 61, 200])
    def test_archive_skill_refuses_shared_and_leaves_tree(self, tier_env, days):
        """tools.skill_usage.archive_skill (reached by the curator's time-based pass, the LLM fork's
        skill_manage delete, `hermes curator prune` and the learning delete) refuses a shared skill at any
        idle age with include_shared_dirs ON: no move, no .archive, no commit, no dirt."""
        import agent.skill_utils as su
        importlib.reload(su)
        import tools.skill_usage as usage
        importlib.reload(usage)
        data = usage.load_usage()
        data["cron-alert-discipline"] = {**usage._empty_record(), **_record(days)}
        usage.save_usage(data)
        home, shared = tier_env["home"], tier_env["shared"]
        head = _git(home, "rev-parse", "HEAD").stdout
        ok, msg = usage.archive_skill("cron-alert-discipline")
        assert not ok and "read-only" in msg, msg
        assert (tier_env["small"] / "SKILL.md").is_file()
        assert not list(shared.glob("*/.archive")) and not list(shared.glob("*-aux"))
        assert not (home / "skills" / ".archive" / "cron-alert-discipline").exists()
        assert _git(home, "rev-parse", "HEAD").stdout == head
        assert _git(home, "status", "--porcelain", "--untracked-files=all", "--", "skills-shared").stdout == ""

    def test_archive_skill_still_readonly_flag_off(self, git_env, monkeypatch):
        (git_env["home"] / "config.yaml").write_text(
            (git_env["home"] / "config.yaml").read_text().replace(
                "include_shared_dirs: true", "include_shared_dirs: false"
            ),
            encoding="utf-8",
        )
        import agent.skill_utils as su
        importlib.reload(su)
        import tools.skill_usage as usage
        importlib.reload(usage)
        ok, msg = usage.archive_skill("cron-alert-discipline")
        assert not ok
        assert "read-only" in msg
        assert git_env["small"].exists()
