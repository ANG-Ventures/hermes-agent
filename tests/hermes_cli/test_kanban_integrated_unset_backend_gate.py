"""Integrated release gate for kanban store slice 1 with ``kanban.backend`` unset (S1-F).

Slice 1 put a record-store seam under the kanban verbs: ``SqliteRecordStore`` and the
board-owner backend setting (S1-B), the worker tools routed through it (S1-C1) and the CLI
routed through it (S1-C2). Each card proved its own module against a baseline derived from
that module alone. This gate proves the slice as one change, on the integrated tree, through
the public entry points (``hermes kanban`` handlers, the registered ``kanban_*`` tools, the
two worker env bridges), with the backend setting unset:

``test_integrated_unset_backend_gate`` (hermetic, every CI run)
  PRE arm   the checkout with BOTH routed modules turned back into direct calls at once
            (``hermes_cli/kanban.py`` via the S1-C2 inversion, ``tools/kanban_tools.py`` via
            the S1-C1 inversion), loaded in place of the checkout's;
  POST arm  the checkout as is.
  Both run both public scenarios (the S1-A lifecycle oracle and the S1-C1 worker-tool
  scenario). Required: every declared effect on both arms; identical output and exit code,
  ordered write/transaction statements, committed rows, home files, board connections and
  how each ended (closed / open / left in a transaction), and board schema at every step;
  no runtime module loaded on POST that PRE does not load, the backend-setting module never
  imported and never called; POST really dispatches through the store on both surfaces
  (CLI and tool steps). Then live mutants of the integrated tree -- a CLI call site, a tool
  call site, the adapter's own delegation in ``kanban_db.py``, a batch read on its own
  connection, and a hot-path import of the backend-setting module -- must each go red, the
  step-level ones at the first step they affect and not before.

Approved local exceptions, pinned here (``PINNED_EXCEPTIONS``): none between PRE and
POST at the public surface. The board's init receipt (``kanban_initialization.signature``)
is a sha256 of the store source files ON DISK, so a separate-tree run (pre-slice checkout vs
this one) differs there as it does for any edit of ``kanban_db.py``; the arms here share the
disk files and differ only in the modules they load, so it compares equal.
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
ARM_MODULE = "tests.hermes_cli.kanban_integrated_gate_arm"
SCENARIOS = {
    "lifecycle": oracle.SCENARIO_PATH,
    "worker": REPO / "tests" / "tools" / "fixtures" / "kanban_worker_store_parity_scenario.json",
}
COMPONENTS = (*oracle.COMPONENTS, "conns", "schema")
CLI_REL, TOOLS_REL, DB_REL = "hermes_cli/kanban.py", "tools/kanban_tools.py", "hermes_cli/kanban_db.py"
MODULE_OF = {"hermes_cli/config_defaults.py": "hermes_cli.config_defaults", DB_REL: "hermes_cli.kanban_db",
             CLI_REL: "hermes_cli.kanban", TOOLS_REL: "tools.kanban_tools"}
BACKEND_SETTING = "hermes_cli.kanban_backend_setting"
PINNED_EXCEPTIONS: tuple = ()

# (name, file, exact text, replacement, scenario, first step it must change; None = module check)
MUTANTS = (
    ("cli_timed_wake_time", CLI_REL,
     "                    expected_run_id=_worker_run_id_for(tid),\n                    wake_at=wake_at,\n                )\n",
     "                    expected_run_id=_worker_run_id_for(tid),\n                    wake_at=wake_at + 1,\n                )\n",
     "lifecycle", "schedule_timed"),
    ("cli_batch_read_own_connection", CLI_REL,
     "kb.SqliteRecordStore(conn).get_task(task_id)\n            if task is None:\n",
     "kb.SqliteRecordStore(kbc.connect()).get_task(task_id)\n            if task is None:\n",
     "lifecycle", "set_model_batch_refused"),
    ("tool_comment_body", TOOLS_REL,
     "            tid, author=author, body=str(body), run_id=run_id, session_ref=session_ref)\n",
     "            tid, author=author, body=str(body) + \".\", run_id=run_id, session_ref=session_ref)\n",
     "lifecycle", "tool_comment"),
    ("store_delegation_drops_run", DB_REL,
     "        return add_comment(self.conn, *args, **kwargs)\n",
     "        return add_comment(self.conn, *args, **{**kwargs, \"run_id\": None})\n",
     "lifecycle", "tool_comment"),
    ("hot_path_setting_import", CLI_REL,
     "\nfrom __future__ import annotations\n",
     "\nfrom __future__ import annotations\nimport hermes_cli.kanban_backend_setting  # noqa: F401\n",
     "worker", None),
)


# ---------------------------------------------------------------------------
# arms
# ---------------------------------------------------------------------------

def _arm(tmp_path: Path, name: str, scenario: Path, overrides: dict | None = None) -> dict:
    home = tmp_path / "homes" / name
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
        [sys.executable, "-m", ARM_MODULE, "--out", str(out), "--scenario", str(scenario)],
        cwd=str(REPO), env=env, capture_output=True, text=True, encoding="utf-8", timeout=900,
    )
    assert proc.returncode == 0, f"arm {name} failed rc={proc.returncode}:\n{proc.stderr[-4000:]}"
    return json.loads(out.read_text(encoding="utf-8-sig"))


def _run_arms(tmp_path: Path, jobs: dict) -> dict:
    with ThreadPoolExecutor(max_workers=min(len(jobs), max(2, os.cpu_count() or 2), 12)) as pool:
        futures = {name: pool.submit(_arm, tmp_path, name, sc, ov) for name, (sc, ov) in jobs.items()}
        return {name: f.result() for name, f in futures.items()}


# POST arm traces (the checkout as is) per scenario. Both tests compare against the same POST arm, so the
# first test to run builds it inside its own call and the other reuses it: 2 of the file's 13 arm runs.
_POST_TRACES: dict = {}


def _run_arms_with_post(tmp_path: Path, jobs: dict) -> dict:
    """``_run_arms`` plus a ``post-<scenario>`` trace for every scenario, built once per process."""
    missing = {f"post-{s}": (p, None) for s, p in SCENARIOS.items() if s not in _POST_TRACES}
    traces = _run_arms(tmp_path, {**jobs, **missing})
    for s in SCENARIOS:
        _POST_TRACES.setdefault(s, traces.get(f"post-{s}"))
        traces[f"post-{s}"] = _POST_TRACES[s]
    return traces


def _write(root: Path, rel: str, text: str) -> str:
    dst = root / rel
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_text(text, encoding="utf-8")
    return str(dst)


def _cut(tmp_path: Path, name: str, scenario: Path, last_step: str | None) -> Path:
    data = json.loads(scenario.read_text(encoding="utf-8-sig"))
    if last_step is not None:
        ids = [s["id"] for s in data["steps"]]
        assert last_step in ids, f"{name}: step {last_step!r} not in {scenario.name}"
        data = {**data, "steps": data["steps"][:ids.index(last_step) + 1]}
    return Path(_write(tmp_path / "scenarios", f"{name}.json", json.dumps(data)))


def first_divergence(a: dict, b: dict):
    for sa, sb in zip(a["steps"], b["steps"]):
        assert sa["id"] == sb["id"], (sa["id"], sb["id"])
        for comp in COMPONENTS:
            if sa[comp] != sb[comp]:
                return sa["id"], comp, oracle._diff_detail(sa[comp], sb[comp])
    if len(a["steps"]) != len(b["steps"]):
        return "<end>", "length", f"{len(a['steps'])} vs {len(b['steps'])} steps"
    return None


def _assert_parity(before: dict, after: dict, label: str, overrides: dict) -> None:
    """``before`` (pre-slice routing, loaded from ``overrides``) vs ``after`` (the checkout)."""
    for scen, path in SCENARIOS.items():
        # the override really took effect: every seam module came from where the arm says
        for mod, file in before[scen]["module_files"].items():
            want = overrides.get(mod, str(REPO / (mod.replace(".", "/") + ".py")))
            assert file == want, f"{label}/{scen}: {mod} loaded from {file}, expected {want}"
        for mod, file in after[scen]["module_files"].items():
            assert file == str(REPO / (mod.replace(".", "/") + ".py")), (mod, file)
        scenario = json.loads(path.read_text(encoding="utf-8-sig"))
        ids = [s["id"] for s in scenario["steps"]]
        for arm_name, trace in ((label, before[scen]), ("post", after[scen])):
            failures = oracle.check_expectations(trace, scenario)
            assert not failures, f"{arm_name}/{scen}: fixture effects missing:\n" + "\n".join(failures)
            assert [s["id"] for s in trace["steps"]] == ids
            assert BACKEND_SETTING not in trace["modules"], f"{arm_name}/{scen}: {BACKEND_SETTING} imported"
            assert trace["backend_setting_calls"] == [], trace["backend_setting_calls"]
            states = {c for s in trace["steps"] for c in s["conns"]}
            assert states <= {"closed"}, f"{arm_name}/{scen}: a board connection outlived its step: {states}"
        div = first_divergence(before[scen], after[scen])
        assert div is None, f"{scen}: post differs from {label}: {div}"
        new_modules = sorted(set(after[scen]["modules"]) - set(before[scen]["modules"]))
        assert not new_modules, f"{scen}: runtime modules loaded only after the slice: {new_modules}"
        assert not any(s["store"] for s in before[scen]["steps"]), f"{label}/{scen} reached the store"


def _assert_store_dispatch(after: dict) -> None:
    """The changed input reaches the changed path: CLI and tool steps both go through the store."""
    for scen, path in SCENARIOS.items():
        scenario = json.loads(path.read_text(encoding="utf-8-sig"))
        surface = {s["id"]: s["surface"] for s in scenario["steps"]}
        reached = {surface[s["id"]] for s in after[scen]["steps"] if s["store"]}
        assert {"cli", "tool"} <= reached, f"{scen}: store reached only from {sorted(reached)}"


# ---------------------------------------------------------------------------
# the gate
# ---------------------------------------------------------------------------

@pytest.mark.platforms("linux")
@pytest.mark.slow_test(240, reason="parallel arm subprocesses, up to ~10 s CPU each; the gate took ~20 s on an idle pool host and 58.8 s on a loaded ci-box, main 48aa5ea4 ran past the 60 s default (run 49306016462); 4x the loaded run (t_202f193d)")
def test_integrated_unset_backend_gate(tmp_path):
    from tests.tools.kanban_worker_store_parity import unroute
    from tests.hermes_cli.test_kanban_cli_entrypoint_parity import baseline_source

    src = {rel: (REPO / rel).read_text(encoding="utf-8-sig") for rel in (CLI_REL, TOOLS_REL, DB_REL)}
    cli_pre, n_cli = baseline_source(src[CLI_REL])
    tools_pre, n_tools = unroute(src[TOOLS_REL])
    assert n_cli >= 70 and n_tools >= 30, (n_cli, n_tools)
    pre = {MODULE_OF[CLI_REL]: _write(tmp_path / "pre", CLI_REL, cli_pre),
           MODULE_OF[TOOLS_REL]: _write(tmp_path / "pre", TOOLS_REL, tools_pre)}

    jobs: dict = {}
    for scen, path in SCENARIOS.items():
        jobs[f"pre-{scen}"] = (path, pre)
    for name, rel, old, new, scen, first in MUTANTS:
        assert src[rel].count(old) == 1, f"mutant {name}: text not found exactly once in {rel}: {old!r}"
        override = {MODULE_OF[rel]: _write(tmp_path / "mutants" / name, rel, src[rel].replace(old, new))}
        cut_at = first if first is not None else json.loads(
            SCENARIOS[scen].read_text(encoding="utf-8-sig"))["steps"][0]["id"]
        jobs[f"mutant-{name}"] = (_cut(tmp_path, name, SCENARIOS[scen], cut_at), override)
    traces = _run_arms_with_post(tmp_path, jobs)

    before = {s: traces[f"pre-{s}"] for s in SCENARIOS}
    after = {s: traces[f"post-{s}"] for s in SCENARIOS}
    assert PINNED_EXCEPTIONS == ()
    _assert_parity(before, after, "pre", pre)
    _assert_store_dispatch(after)

    for name, _rel, _old, _new, scen, first in MUTANTS:
        mutant = traces[f"mutant-{name}"]
        if first is None:
            assert BACKEND_SETTING in mutant["modules"], f"mutant {name}: hot-path import went unnoticed"
            continue
        div = first_divergence(after[scen], mutant)
        assert div is not None and div[0] != "<end>", f"mutant {name} went unnoticed"
        assert div[0] == first, f"mutant {name}: first divergence at {div}, expected step {first!r}"
