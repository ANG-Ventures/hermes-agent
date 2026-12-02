"""Orchestrator-level e2e: run_curator_review never touches skills-shared/.

Exercised through the REAL orchestrator entry point against a temp HERMES_HOME git repo (real imports,
LLM stubbed). The curator's shared rung (60 d -> <group>-aux, 120 d -> .archive), the shared split pass and
their git manifest/recovery were removed on 2026-12-01 (Discord 1577551686237683752), so with
include_shared_dirs on OR off a run moves nothing, splits nothing and commits nothing in skills-shared/.
"""

from __future__ import annotations

import importlib
import subprocess
import textwrap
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


# A fleet-shaped root always deploys the exec-tier reader; a skills-shared/ tree without it is a broken
# deploy that skill_manage refuses (t_e5af9a95). This stub classifies everything as prose.
_TIER_STUB = "def load():\n    return []\ndef tier(path, rules):\n    return 'prose'\n"


def _plant_tier_reader(root):
    (root / "scripts" / "lib").mkdir(parents=True, exist_ok=True)
    (root / "scripts" / "lib" / "autocommit_tier.py").write_text(_TIER_STUB)


@pytest.fixture
def orch_env(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    (home / "skills").mkdir(parents=True)
    shared = home / "skills-shared"
    (shared / "smart-home").mkdir(parents=True)
    _plant_tier_reader(home)
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)

    _git(home, "init", "-q")
    _git(home, "config", "user.email", "curator-test@example.com")
    _git(home, "config", "user.name", "Curator Test")

    big = _mk_big_skill(shared, "smart-home", "clanker-e2e")

    (home / "config.yaml").write_text(textwrap.dedent(f"""\
        skills:
          external_dirs:
            - {shared / 'smart-home'}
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
    import tools.skill_usage as usage
    importlib.reload(usage)
    import agent.curator as curator
    importlib.reload(curator)

    monkeypatch.setattr(curator, "_run_llm_review", lambda prompt: {
        "final": "", "summary": "stub", "model": "", "provider": "",
        "tool_calls": [], "error": None,
    })
    monkeypatch.setattr(curator, "_load_config", lambda: {
        "include_shared_dirs": True,
        "split_over_kb": 100,
        "consolidate": False,
    })

    yield {"home": home, "shared": shared, "big": big, "curator": curator}


_SKILL_TIER = "DEFAULT_IDLE_DAYS = 60\nDEFAULT_ARCHIVE_DAYS = 120\n"
_GATE_OPEN = ("import argparse, json\nap = argparse.ArgumentParser(); ap.add_argument('--home');"
              " ap.add_argument('--json', action='store_true'); ap.add_argument('names', nargs='+')\n"
              "a = ap.parse_args()\n"
              "print(json.dumps({'ok': True, 'skills': {n: {'archivable': True, 'blockers': []} for n in a.names}}))\n")


def test_flag_on_run_never_touches_a_shared_skill(orch_env):
    """include_shared_dirs ON, a shared skill idle 200 d with every archive gate open, an oversized shared
    SKILL.md over split_over_kb: one real run moves nothing, splits nothing, commits nothing and writes no
    shared snapshot. On the pre-2026-12-01 code this run committed a split and moved the idle skill."""
    curator, home, shared = orch_env["curator"], orch_env["home"], orch_env["shared"]
    (home / "scripts" / "lib" / "skill_tier.py").write_text(_SKILL_TIER, encoding="utf-8")
    (home / "scripts" / "skill-archive-gate.py").write_text(_GATE_OPEN, encoding="utf-8")
    idle = shared / "smart-home" / "idle-shared"
    idle.mkdir()
    (idle / "SKILL.md").write_text("---\nname: idle-shared\ndescription: t\n---\n\nbody\n", encoding="utf-8")
    _git(home, "add", "-A")
    _git(home, "commit", "-q", "-m", "baseline")
    import tools.skill_usage as usage
    from datetime import datetime, timedelta, timezone
    ts = (datetime.now(timezone.utc) - timedelta(days=200)).isoformat()
    data = usage.load_usage()
    data["idle-shared"] = {**usage._empty_record(), "created_by": "agent", "created_at": ts,
                           "last_used_at": ts, "last_activity_at": ts, "use_count": 1, "state": "active"}
    usage.save_usage(data)
    before = {p.relative_to(shared): p.read_bytes() for p in shared.rglob("*") if p.is_file()}
    assert curator.get_include_shared_dirs() is True

    result = curator.run_curator_review(synchronous=True, consolidate=False)

    after = {p.relative_to(shared): p.read_bytes() for p in shared.rglob("*") if p.is_file()}
    assert after == before, result
    assert _git(home, "log", "-1", "--pretty=%s").stdout.strip() == "baseline"
    assert _git(home, "status", "--porcelain", "--untracked-files=all", "--", "skills-shared/").stdout == ""
    backups = home / "skills" / ".curator_backups"
    assert not (backups.is_dir() and any(p.name.startswith("shared-") for p in backups.iterdir()))


def test_ac1_flag_off_run_is_no_op_on_shared(orch_env, monkeypatch):
    curator = orch_env["curator"]
    monkeypatch.setattr(curator, "_load_config", lambda: {
        "split_over_kb": 100,  # include_shared_dirs absent → off
        "consolidate": False,
    })
    before = (orch_env["big"] / "SKILL.md").read_bytes()
    curator.run_curator_review(synchronous=True, consolidate=False)
    assert (orch_env["big"] / "SKILL.md").read_bytes() == before
    log = _git(orch_env["home"], "log", "-1", "--pretty=%s").stdout.strip()
    assert log == "baseline"
    st = _git(orch_env["home"], "status", "--porcelain",
              "--untracked-files=all", "--",
              "skills-shared/").stdout.strip()
    # nothing but (possibly) the lockfile
    lines = [ln for ln in st.splitlines() if ".curator.lock" not in ln]
    assert lines == []
