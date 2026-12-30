"""Prism round 1 on hermes-agent#2192 (t_776ae7bc): the curator's 60/120 ladder.

- 2026-12-01 ruling (Discord 1577551686237683752): shared skills never reach apply_automatic_transitions,
  even with include_shared_dirs on (the shared rung was removed; the weekly sweep owns <group>-aux).
- fd080ab7976d: a fleet tier library that exists but cannot be read skips the tick (no config.yaml fallback).
- 12ed22fe3321: the batch gate cache is keyed by fleet root.
- t_9c1f1ff7: the tier module loads when it defines a @dataclass (registered in sys.modules before exec).
- d7a3b4d58362 / dc27fb68fc94: the effective config defaults are 60/120 (real loader, no _load_config stub).
"""
from __future__ import annotations

import importlib
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest


def _write_skill(base: Path, name: str) -> Path:
    d = base / name
    d.mkdir(parents=True, exist_ok=True)
    (d / "SKILL.md").write_text(f"---\nname: {name}\ndescription: t\n---\n\nbody\n", encoding="utf-8")
    return d


def _record(days: int) -> dict:
    ts = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    return {"created_by": "agent", "created_at": ts, "last_used_at": ts, "last_activity_at": ts,
            "use_count": 1, "state": "active"}


@pytest.fixture
def env(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    (home / "skills").mkdir(parents=True)
    shared = home / "skills-shared"
    (shared / "devops").mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    (home / "config.yaml").write_text(
        "skills:\n  external_dirs:\n    - %s\ncurator:\n  include_shared_dirs: true\n" % (shared / "devops"),
        encoding="utf-8")
    import agent.skill_utils as su
    importlib.reload(su)
    import tools.skill_usage as u
    importlib.reload(u)
    import agent.curator as c
    importlib.reload(c)
    import agent.curator_shared as cs
    importlib.reload(cs)
    monkeypatch.setattr(u, "_prune_builtins_enabled", lambda: False)
    return {"home": home, "shared": shared, "c": c, "u": u, "cs": cs}


def test_shared_skill_never_reaches_the_automatic_transition_loop(env, monkeypatch):
    c, u = env["c"], env["u"]
    assert c.get_include_shared_dirs() is True
    _write_skill(env["shared"] / "devops", "idle-shared")
    data = u.load_usage()
    data["idle-shared"] = _record(200)
    u.save_usage(data)
    monkeypatch.setattr(c, "_fleet_ladder", lambda: None)
    seen = []
    monkeypatch.setattr(u, "archive_skill", lambda name: (seen.append(name), (True, "archived to x"))[1])
    counts = c.apply_automatic_transitions()
    assert seen == []
    assert counts["archived"] == 0 and counts["checked"] == 0
    assert (env["shared"] / "devops" / "idle-shared" / "SKILL.md").is_file()


def test_tier_module_with_a_dataclass_loads(env):
    """The live scripts/lib/skill_tier.py defines a @dataclass; exec_module without a sys.modules entry raised
    AttributeError ('NoneType' object has no attribute '__dict__') and every curator tick skipped."""
    c, cs = env["c"], env["cs"]
    lib = env["home"] / "scripts" / "lib"
    lib.mkdir(parents=True)
    (lib / "skill_tier.py").write_text(
        "from __future__ import annotations\nfrom dataclasses import dataclass\n\n@dataclass\nclass Tier:\n    name: str\n\n"
        "DEFAULT_IDLE_DAYS = 60\nDEFAULT_ARCHIVE_DAYS = 120\n", encoding="utf-8")
    assert cs.ladder_days(env["home"]) == (60.0, 120.0)
    assert c._fleet_ladder() == (60.0, 120.0)


def test_unreadable_fleet_tier_skips_the_tick(env, monkeypatch):
    c, u = env["c"], env["u"]
    lib = env["home"] / "scripts" / "lib"
    lib.mkdir(parents=True)
    (lib / "skill_tier.py").write_text("raise RuntimeError('half-written')\n", encoding="utf-8")
    _write_skill(env["home"] / "skills", "local-20d")
    data = u.load_usage()
    data["local-20d"] = _record(20)
    u.save_usage(data)
    monkeypatch.setattr(c, "_load_config", lambda: {"stale_after_days": 14, "archive_after_days": 30})
    counts = c.apply_automatic_transitions()
    assert counts.get("skipped_unreadable_tier") == 1
    assert counts["marked_stale"] == 0 and counts["archived"] == 0
    assert u.get_record("local-20d")["state"] == "active"


def test_gate_cache_is_keyed_by_fleet_root(env, tmp_path):
    cs = env["cs"]
    gate = ("import argparse, json, os\nap = argparse.ArgumentParser(); ap.add_argument('--home');"
            " ap.add_argument('--json', action='store_true'); ap.add_argument('names', nargs='+')\n"
            "a = ap.parse_args(); bl = json.load(open(os.path.join(a.home, 'bl.json'), encoding='utf-8-sig'))\n"
            "print(json.dumps({'ok': True, 'skills': {n: {'archivable': not bl.get(n), 'blockers': bl.get(n, [])}"
            " for n in a.names}}))\n")
    roots = []
    for name, bl in (("A", {}), ("B", {"s": ["pinned (cron/launchd/symlink)"]})):
        r = tmp_path / name
        (r / "scripts").mkdir(parents=True)
        (r / "scripts" / "skill-archive-gate.py").write_text(gate, encoding="utf-8")
        (r / "bl.json").write_text(json.dumps(bl), encoding="utf-8")
        roots.append(r)
    with cs.archive_batch():
        assert cs.archive_gate(["s"], roots[0]) == {"s": (True, [])}
        assert cs.archive_gate(["s"], roots[1]) == {"s": (False, ["pinned (cron/launchd/symlink)"])}


def test_effective_default_windows_are_60_120_with_the_real_loader(env):
    """No _load_config stub: DEFAULT_CONFIG merges in. A plain install (no fleet tier lib) reads 60/120."""
    c = env["c"]
    assert c._fleet_ladder() is None
    assert (c.get_stale_after_days(), c.get_archive_after_days()) == (60, 120)


_TIER_CONSTS = "DEFAULT_IDLE_DAYS = 60\nDEFAULT_ARCHIVE_DAYS = 120\n"
_GATE_COUNTING = ("import argparse, json, os\nap = argparse.ArgumentParser(); ap.add_argument('--home');"
                  " ap.add_argument('--json', action='store_true'); ap.add_argument('names', nargs='+')\n"
                  "a = ap.parse_args()\nopen(os.path.join(a.home, 'gate-calls.log'), 'a').write(' '.join(a.names) + '\\n')\n"
                  "print(json.dumps({'ok': True, 'skills': {n: {'archivable': True, 'blockers': []} for n in a.names}}))\n")


def _plant_own_idle(env, names, days=200):
    u = env["u"]
    data = u.load_usage()
    for n in names:
        _write_skill(env["home"] / "skills", n)
        data[n] = _record(days)
    u.save_usage(data)


@pytest.mark.parametrize("gate", [None, "import sys\nsys.exit(3)\n"], ids=["gate-missing", "gate-fails"])
def test_own_profile_archive_fails_closed_without_a_working_gate(env, gate):
    """On a fleet tree an own-profile archive passes scripts/skill-archive-gate.py; a missing gate or one that
    exits non-zero refuses every name, so nothing moves to .archive."""
    c, home = env["c"], env["home"]
    (home / "scripts" / "lib").mkdir(parents=True)
    (home / "scripts" / "lib" / "skill_tier.py").write_text(_TIER_CONSTS, encoding="utf-8")
    if gate is not None:
        (home / "scripts" / "skill-archive-gate.py").write_text(gate, encoding="utf-8")
    _plant_own_idle(env, ["local-a", "local-b"])
    counts = c.apply_automatic_transitions()
    assert counts["archived"] == 0, counts
    for n in ("local-a", "local-b"):
        assert (home / "skills" / n / "SKILL.md").is_file()
        assert not (home / "skills" / ".archive" / n).exists()
        assert env["u"].get_record(n)["state"] != env["u"].STATE_ARCHIVED


def test_own_profile_archive_batch_runs_the_gate_once(env):
    """One curator pass archives its own-profile candidates with ONE gate scan for the whole batch."""
    c, home = env["c"], env["home"]
    (home / "scripts" / "lib").mkdir(parents=True)
    (home / "scripts" / "lib" / "skill_tier.py").write_text(_TIER_CONSTS, encoding="utf-8")
    (home / "scripts" / "skill-archive-gate.py").write_text(_GATE_COUNTING, encoding="utf-8")
    _plant_own_idle(env, ["local-a", "local-b", "local-c"])
    counts = c.apply_automatic_transitions()
    assert counts["archived"] == 3, counts
    calls = (home / "gate-calls.log").read_text(encoding="utf-8").splitlines()
    assert len(calls) == 1, calls


def test_tier_module_that_raises_leaves_no_half_built_module(env):
    """Prism 4b41fb473877: a tier script that raises during exec_module must not stay in sys.modules."""
    import sys
    cs = env["cs"]
    lib = env["home"] / "scripts" / "lib"
    lib.mkdir(parents=True)
    (lib / "skill_tier.py").write_text("DEFAULT_IDLE_DAYS = 60\nraise RuntimeError('half-written')\n",
                                       encoding="utf-8")
    sys.modules.pop("_fleet_skill_tier", None)
    with pytest.raises(RuntimeError):
        cs.ladder_days(env["home"])
    assert "_fleet_skill_tier" not in sys.modules
