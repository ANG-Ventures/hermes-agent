"""The worker tools reach card records only through the SQLite record store, and that
routing changes nothing a caller can see (kanban store slice 1, S1-C1).

Harness: ``kanban_worker_store_parity.py``; scenario (every registered ``kanban_*``
tool, both worker env bridges, distinctive successful and refused fixtures):
``fixtures/kanban_worker_store_parity_scenario.json``.

``test_worker_real_entrypoint_parity`` runs the real entry points (``registry.dispatch``
and the bridges) on two arms in separate processes and board homes:

* BASELINE: ``tools/kanban_tools.py`` with the store routing inverted
  (``store.<fn>(args)`` -> ``kb.<fn>(conn, args)``), loaded in place of the checkout's;
* CHANGED: the checkout's module.

It requires: every declared step effect on both arms; identical output, ordered writes,
committed rows, home files and record calls (function + arguments) at every step; every
record call the changed arm makes goes through ``SqliteRecordStore`` and none on the
baseline does; every routed call site in the module is reached by the scenario. Then each
``ROUTE_MUTANTS`` entry (a wrong call, a store bypass or a changed argument on one route,
edited in a copy of the changed module) must go red at the first step that route serves,
and not before.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from tests.tools import kanban_worker_store_parity as parity
from tests.hermes_cli import kanban_callsite_census as census
from tests.hermes_cli import kanban_public_oracle as oracle

REPO = Path(__file__).resolve().parents[2]
TOOLS_REL = "tools/kanban_tools.py"

# (exact text in tools/kanban_tools.py, its replacement, first step it must change)
ROUTE_MUTANTS = (
    # store bypass: same function, same arguments, straight to kanban_db
    ("    task = store.get_task(tid)\n    _check(task is not None",
     "    task = kb.get_task(conn, tid)\n    _check(task is not None", "tool_show"),
    ("    run = store.latest_run(tid)\n    landed = store.get_task(tid)",
     "    run = kb.latest_run(conn, tid)\n    landed = store.get_task(tid)", "tool_block"),
    ("            task = store.get_task(tid)\n            if task is not None and task.status == \"review\":",
     "            task = kb.get_task(conn, tid)\n            if task is not None and task.status == \"review\":",
     "tool_request_changes_parked"),
    # wrong call on a route
    ('"children": store.child_ids(tid),', '"children": store.parent_ids(tid),', "tool_show"),
    ("return {own_tid, *store.parent_ids(own_tid)}", "return {own_tid, *store.child_ids(own_tid)}",
     "tool_attachment_read"),
    ("parents = store.parent_ids(task.id)", "parents = store.child_ids(task.id)", "tool_list"),
    ("for event in reversed(store.list_events(tid)):", "for event in reversed(store.list_comments(tid)):",
     "tool_show_after_done"),
    # changed argument on a route
    ("return store.build_worker_context(tid, spans)", "return store.build_worker_context(tid)", "tool_show"),
    ("rows = store.list_comments_after(tid, after_id=seen or 0)",
     "rows = store.list_comments_after(tid, after_id=0)", "bridge_inject_steer"),
    ("tid, author=author, body=str(body), run_id=run_id",
     "tid, author=author, body=str(body), run_id=None", "tool_comment"),
    ("tid, str(filename), data,", "tid, str(filename) + \".txt\", data,", "tool_attach_path"),
    ("store.list_attachments(tid)]})", "store.list_attachments(str(tid).upper())]})", "tool_attachments"),
    ("att = store.get_attachment(att_id)", "att = store.get_attachment(att_id - 1)", "tool_attachment_read"),
    ("store.add_comment(str(tid), author=_persisted_identity(), body=body,",
     "store.add_comment(str(tid), author=_persisted_identity(), body=body + \".\",", "tool_block_refused_loud"),
    ("ok = store.block_task(tid, reason=reason, kind=kind,",
     "ok = store.block_task(tid, reason=reason, kind=None,", "tool_block"),
    ("_check(store.unblock_task(tid),", "_check(store.unblock_task(str(tid) + \"x\"),",
     "tool_unblock_missing_refused"),
    ("tid, summary=summary, metadata=metadata, reviewer=reviewer,",
     "tid, summary=summary + \".\", metadata=metadata, reviewer=reviewer,", "tool_request_review_stale_refused"),
    ("tid, reason=reason, expected_run_id=worker_run,", "tid, reason=reason, expected_run_id=None,",
     "tool_request_changes_no_coverage_refused"),
    ("title=str(title).strip(), body=args.get(\"body\")", "title=str(title).strip() + \"!\", body=args.get(\"body\")",
     "tool_create"),
    ("wait = [e for e in store.list_events(new_tid)", "wait = [e for e in store.list_events(self_tid or new_tid)",
     "tool_create"),
    ("parent_id=parent_id, child_id=child_id, kind=kind,", "parent_id=parent_id, child_id=child_id, kind=\"blocks\",",
     "tool_link"),
    ("assignee=args.get(\"assignee\"), status=args.get(\"status\"),",
     "assignee=args.get(\"assignee\"), status=\"done\",", "tool_list"),
    ("tid, result=result, summary=summary, metadata=metadata,",
     "tid, result=result, summary=summary + \".\", metadata=metadata,", "tool_complete_stale_refused"),
    ("tid, result=result, summary=summary, metadata=metadata,",
     "tid, result=result, summary=summary, metadata=None,", "tool_complete"),
)

STEP_COMPONENTS = (*oracle.COMPONENTS, "calls")


def _env(home: Path, overrides: dict | None = None) -> dict:
    # No PYTHONDONTWRITEBYTECODE: bytecode is read from and written to the checkout's
    # __pycache__, as for the pytest process itself. With it set, a checkout without bytecode
    # was recompiled by every arm (~1/3 of an arm's CPU).
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(home),
        "HERMES_HOME": str(home / ".hermes"),
        "PYTHONPATH": str(REPO),
    }
    for key in ("TZ", "LANG", "LC_ALL", "SYSTEMROOT", "TMPDIR"):
        if key in os.environ:
            env[key] = os.environ[key]
    if overrides:
        env["KANBAN_ORACLE_MODULE_OVERRIDES"] = json.dumps(overrides)
    return env


def _arms(tmp_path: Path, jobs: dict[str, tuple]) -> dict[str, dict]:
    """Run every arm (``name -> (overrides, scenario)``), each in its own process and board home.

    The arms are forked from one zygote that pays the interpreter start-up once
    (``parity.serve``); each child takes the environment a fresh ``python -m
    tests.tools.kanban_worker_store_parity`` of that arm would get."""
    spec = []
    for name, (overrides, scenario) in jobs.items():
        home = tmp_path / name
        (home / ".hermes").mkdir(parents=True)
        spec.append({"name": name, "env": _env(home, overrides), "out": str(tmp_path / f"{name}.json"),
                     "scenario": str(scenario) if scenario is not None else None,
                     "log": str(tmp_path / f"{name}.log")})
    zygote_home = tmp_path / "zygote"
    (zygote_home / ".hermes").mkdir(parents=True)
    # longest arm first, so the last ones to start are short and the slots drain together
    spec.sort(key=lambda j: -len(json.loads(Path(j["scenario"] or parity.SCENARIO_PATH).read_text(
        encoding="utf-8-sig"))["steps"]))
    jobs_path, results_path = tmp_path / "jobs.json", tmp_path / "results.json"
    jobs_path.write_text(json.dumps(spec), encoding="utf-8")
    workers = min(len(spec), max(2, os.cpu_count() or 2), 12)
    proc = subprocess.run(
        [sys.executable, "-m", "tests.tools.kanban_worker_store_parity", "--serve",
         str(jobs_path), str(results_path), str(workers)],
        cwd=str(REPO), env=_env(zygote_home), capture_output=True, text=True, encoding="utf-8", timeout=900)
    assert proc.returncode == 0, f"zygote failed rc={proc.returncode}:\n{proc.stderr[-4000:]}"
    rcs = json.loads(results_path.read_text(encoding="utf-8"))
    traces = {}
    for job in spec:
        rc = rcs.get(job["name"])
        log = Path(job["log"]).read_text(encoding="utf-8", errors="replace")
        assert rc == 0, f"arm {job['name']} failed rc={rc}:\n{log[-4000:]}"
        traces[job["name"]] = json.loads(Path(job["out"]).read_text(encoding="utf-8-sig"))
    return traces


def _strip_route(step: dict) -> dict:
    return {**step, "calls": [c[1:] for c in step["calls"]]}


def _first_divergence(a: dict, b: dict, *, routes: bool = True):
    for sa, sb in zip(a["steps"], b["steps"]):
        assert sa["id"] == sb["id"], (sa["id"], sb["id"])
        if not routes:
            sa, sb = _strip_route(sa), _strip_route(sb)
        for comp in STEP_COMPONENTS:
            if sa[comp] != sb[comp]:
                return sa["id"], comp, oracle._diff_detail(sa[comp], sb[comp])
    if len(a["steps"]) != len(b["steps"]):
        return "<end>", "length", f"{len(a['steps'])} vs {len(b['steps'])} steps"
    return None


def _write(tmp_path: Path, rel: str, text: str) -> Path:
    dst = tmp_path / rel
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_text(text, encoding="utf-8")
    return dst


@pytest.mark.platforms("linux")
@pytest.mark.slow_test(180, reason="26 real-entrypoint subprocesses, about 190 CPU-s; 43-48 s alone on a 4-CPU slice; 6 of 16 main push runs ran past 60 s beside 3 xdist workers (t_543a22ca)")
def test_worker_real_entrypoint_parity(tmp_path):
    changed_src = (REPO / TOOLS_REL).read_text(encoding="utf-8-sig")
    scenario = json.loads(parity.SCENARIO_PATH.read_text(encoding="utf-8-sig"))
    step_ids = [s["id"] for s in scenario["steps"]]
    assert len(step_ids) == len(set(step_ids)), "step ids must be unique"

    # the census sees exactly the routed calls the inversion turns back into direct ones
    rows = census.census()["surfaces"][TOOLS_REL]["rows"]
    routed_sites = {r["line"]: r for r in rows if r["kind"] == "store"}
    baseline_src, inverted = parity.unroute(changed_src)
    assert routed_sites and inverted == len(routed_sites), (inverted, len(routed_sites))
    record = {k for k, v in census.frozen_map()["callee_class"].items() if v == "record"}
    direct_record = [r for r in rows if r["kind"] == "handle" and r["callee"] in record]
    assert not direct_record, f"record calls not routed through the store: {direct_record}"

    jobs: dict[str, tuple] = {
        "changed": (None, None),
        "baseline": ({parity.TOOLS_MODULE: str(_write(tmp_path / "baseline", TOOLS_REL, baseline_src))}, None),
    }
    for i, (old, new, first) in enumerate(ROUTE_MUTANTS):
        assert changed_src.count(old) == 1, f"call site to mutate not found exactly once: {old!r}"
        assert first in step_ids, first
        mutant = _write(tmp_path / f"mutant_{i}", TOOLS_REL, changed_src.replace(old, new))
        # the mutant only needs the steps up to the one it must change
        cut = {**scenario, "steps": scenario["steps"][:step_ids.index(first) + 1]}
        cut_path = _write(tmp_path / f"mutant_{i}", "scenario.json", json.dumps(cut))
        jobs[f"mutant_{i}"] = ({parity.TOOLS_MODULE: str(mutant)}, cut_path)
    traces = _arms(tmp_path, jobs)
    changed, baseline = traces["changed"], traces["baseline"]

    # 1. fixture validity: every declared effect is present on both arms
    for name in ("changed", "baseline"):
        failures = oracle.check_expectations(traces[name], scenario)
        assert not failures, f"{name}: fixture effects missing:\n" + "\n".join(failures)
        assert [s["id"] for s in traces[name]["steps"]] == step_ids

    # 2. baseline vs changed: identical output, writes, rows, files and record calls at every step
    assert _first_divergence(baseline, changed, routes=False) is None, (
        _first_divergence(baseline, changed, routes=False))

    # 3. store dispatch: every record call of the changed arm goes through the store, none of the
    #    baseline's does, and the scenario reaches every routed call site
    changed_routes = {c[0] for s in changed["steps"] for c in s["calls"]}
    baseline_routes = {c[0] for s in baseline["steps"] for c in s["calls"]}
    assert changed_routes == {"store"}, changed_routes
    assert baseline_routes == {"direct"}, baseline_routes
    tools_called = {s["tool"] for s in scenario["steps"] if s["surface"] == "tool"}
    from tools.registry import registry
    import tools.kanban_tools  # noqa: F401  (registers the tools)
    registered = {n for n in registry.get_all_tool_names() if n.startswith("kanban_")}
    assert registered <= tools_called, f"registered kanban tools the scenario never calls: {registered - tools_called}"
    unreached = sorted(set(routed_sites) - set(changed["lines"]))
    assert not unreached, "routed call sites the scenario never reaches: " + ", ".join(
        f"{TOOLS_REL}:{ln} {routed_sites[ln]['function']} -> {routed_sites[ln]['callee']}" for ln in unreached)

    # 4. every route mutant goes red at the first step its route serves, not before
    for i, (old, _new, first) in enumerate(ROUTE_MUTANTS):
        div = _first_divergence(changed, traces[f"mutant_{i}"])
        assert div is not None and div[0] != "<end>", f"mutant {i} ({old!r}) went unnoticed"
        assert div[0] == first, f"mutant {i} ({old!r}): first divergence at {div}, expected step {first!r}"
