"""Public-entry lifecycle oracle (kanban store slice 1, S1-A).

The harness and its step-by-step comparison live in ``kanban_public_oracle.py``;
the scenario (steps + the effect each step must have) is the fixture
``fixtures/kanban_public_oracle_scenario.json``. This test proves the oracle is
fit to guard the store rewiring:

1. two reference arms (this checkout, separate board homes, separate
   processes) each show every declared effect -- the fixture is valid, e.g. the
   child's claim is refused while its parent is open and wins once it is done;
2. the two reference arms are identical at every step (output, ordered writes,
   committed rows, home files);
3. a deliberately changed PUBLIC call site -- the CLI's timed-wake write and the
   ``kanban_comment`` tool's comment write, each edited in a copy of the real
   module file and loaded in place of the checkout's -- makes the comparison go
   red at the first step that call site affects, and not before.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from tests.hermes_cli import kanban_public_oracle as oracle

REPO = Path(__file__).resolve().parents[2]

# (module, file, exact source text, its replacement, first step it must change)
CALL_SITE_MUTANTS = (
    (
        "hermes_cli.kanban", "hermes_cli/kanban.py",
        "                conn, tid, wake_at=wake_at, actor=author, reason=reason, wait=getattr(args, \"wait\", None),\n",
        "                conn, tid, wake_at=wake_at + 1, actor=author, reason=reason, wait=getattr(args, \"wait\", None),\n",
        "schedule_timed",
    ),
    (
        "tools.kanban_tools", "tools/kanban_tools.py",
        "            tid, author=author, body=str(body), run_id=run_id, session_ref=session_ref)\n",
        "            tid, author=author, body=str(body) + \".\", run_id=run_id, session_ref=session_ref)\n",
        "tool_comment",
    ),
)


def _arm(tmp_path: Path, name: str, overrides: dict | None = None) -> dict:
    home = tmp_path / name
    (home / ".hermes").mkdir(parents=True)
    out = tmp_path / f"{name}.json"
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(home),
        "HERMES_HOME": str(home / ".hermes"),
        "PYTHONPATH": str(REPO),
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    for key in ("TZ", "LANG", "LC_ALL", "SYSTEMROOT", "TMPDIR"):
        if key in os.environ:
            env[key] = os.environ[key]
    if overrides:
        env["KANBAN_ORACLE_MODULE_OVERRIDES"] = json.dumps(overrides)
    proc = subprocess.run(
        [sys.executable, "-m", "tests.hermes_cli.kanban_public_oracle", "--out", str(out)],
        cwd=str(REPO), env=env, capture_output=True, text=True, encoding="utf-8", timeout=900,
    )
    assert proc.returncode == 0, f"arm {name} failed rc={proc.returncode}:\n{proc.stderr[-4000:]}"
    return json.loads(out.read_text(encoding="utf-8-sig"))


def _mutant_file(tmp_path: Path, rel: str, old: str, new: str) -> Path:
    src = (REPO / rel).read_text(encoding="utf-8-sig")
    assert src.count(old) == 1, f"call site to mutate not found exactly once in {rel}: {old!r}"
    dst = tmp_path / "mutants" / rel
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_text(src.replace(old, new), encoding="utf-8")
    return dst


@pytest.mark.parametrize("pin", ["HERMES_KANBAN_DB", "HERMES_KANBAN_HOME"])
def test_full_arm_refuses_inherited_kanban_path_pin(tmp_path, pin):
    """A pin the runtime honours ahead of HERMES_HOME would point the arm at a real board."""
    home = tmp_path / "scratch"
    home.mkdir()
    real = tmp_path / "real-board"
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(tmp_path),
        "HERMES_HOME": str(home),
        "PYTHONPATH": str(REPO),
        pin: str(real / "kanban.db") if pin == "HERMES_KANBAN_DB" else str(real),
    }
    proc = subprocess.run(
        [sys.executable, "-m", "tests.hermes_cli.kanban_public_oracle", "--out", str(tmp_path / "t.json")],
        cwd=str(REPO), env=env, capture_output=True, text=True, encoding="utf-8", timeout=120,
    )
    assert proc.returncode == 2, proc.stderr
    assert f"kanban path pins in the environment: {pin}" in proc.stderr
    assert not real.exists() and not any(home.iterdir()) and not (tmp_path / "t.json").exists()


@pytest.mark.platforms("linux")
def test_public_lifecycle_oracle_on_frozen_runtime(tmp_path):
    scenario = json.loads(oracle.SCENARIO_PATH.read_text(encoding="utf-8-sig"))
    step_ids = [s["id"] for s in scenario["steps"]]
    assert len(step_ids) == len(set(step_ids)), "step ids must be unique"

    jobs = {"ref_a": None, "ref_b": None}
    for mod, rel, old, new, _first in CALL_SITE_MUTANTS:
        jobs[f"mutant_{mod}"] = {mod: str(_mutant_file(tmp_path, rel, old, new))}
    with ThreadPoolExecutor(max_workers=len(jobs)) as pool:
        futures = {name: pool.submit(_arm, tmp_path, name, ov) for name, ov in jobs.items()}
        traces = {name: f.result() for name, f in futures.items()}

    # 1. fixture validity: every declared effect is present, on both reference arms
    for name in ("ref_a", "ref_b"):
        failures = oracle.check_expectations(traces[name], scenario)
        assert not failures, f"{name}: fixture effects missing:\n" + "\n".join(failures)
        assert [s["id"] for s in traces[name]["steps"]] == step_ids

    # 2. reference vs reference: identical at every step
    assert oracle.first_divergence(traces["ref_a"], traces["ref_b"]) is None, (
        oracle.first_divergence(traces["ref_a"], traces["ref_b"]))

    # 3. a changed public call site goes red at the first step it affects
    for mod, _rel, _old, _new, first in CALL_SITE_MUTANTS:
        div = oracle.first_divergence(traces["ref_a"], traces[f"mutant_{mod}"])
        assert div is not None, f"mutated call site in {mod} went unnoticed"
        assert div[0] == first, f"mutant in {mod}: first divergence at {div}, expected step {first!r}"
