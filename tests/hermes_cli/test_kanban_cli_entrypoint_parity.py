"""CLI record calls through the record store change nothing (kanban store slice 1, S1-C2).

``hermes_cli/kanban.py`` routes every card-record call (the ``record`` class of the
call-site map) through ``kb.SqliteRecordStore(conn).<fn>(...)`` on the connection the
verb already holds. This test drives the real CLI entry points (``kanban_command`` in
process and, for the dead-claimer steps, a child process) through the S1-A public
oracle scenario on separate scratch homes and compares, step by step:

* the BASELINE arm: this ``kanban.py`` with every adapter call turned back into the
  direct ``kb.<fn>(conn, ...)`` call it replaced (``baseline_source``), loaded in place
  of the checkout's module -- the pre-change routing, rebuilt from the current file so
  it never drifts from unrelated edits;
* the BRANCH arm: the checkout as is.

Per step it compares exit code, stdout/stderr, tool JSON, the ordered write and
transaction statements, every committed row, the home files, and how many board
connections the step opened. The branch arm must also really dispatch through the
adapter (``REQUIRED_CLI_STORE_CALLS``), and each mutant of a real adapter call site
(send-back routed as request-changes, the timed-wake time, the attachment target, the
set-model batch's selection argument, a batch read on its own connection) must go red
at the first step that call site affects, and not before.

Run as ``python -m tests.hermes_cli.test_kanban_cli_entrypoint_parity --out F`` it is
one arm (the oracle's ``main`` with the adapter and connection counters installed).
"""

from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
CLI_REL = "hermes_cli/kanban.py"
STORE = "SqliteRecordStore"

# Adapter methods the scenario's CLI steps must reach on the branch arm.
REQUIRED_CLI_STORE_CALLS = frozenset({
    "add_comment", "archive_task", "assign_task", "block_task", "child_links", "complete_task",
    "create_task", "delete_archived_task", "delete_attachment", "edit_task", "get_task",
    "latest_run", "latest_summary", "link_tasks", "list_attachments", "list_comments", "list_events",
    "list_runs", "max_event_id", "near_duplicate_warning", "parent_links", "promote_task",
    "request_changes", "request_review", "request_sendback", "requeue_task", "schedule_task",
    "set_task_priority", "store_attachment_bytes", "triage_resolve_task", "unblock_task",
    "unlink_tasks",
})

# (name, exact text in the branch kanban.py, its replacement, first step it must change)
CALL_SITE_MUTANTS = (
    ("sendback_as_changes",
     ".request_sendback(tid, payload=payload)",
     ".request_changes(tid, reason=str(payload.get(\"summary\")))",
     "sendback_ci_red"),
    ("timed_wake_time",
     "                expected_run_id=_worker_run_id_for(tid),\n                wake_at=wake_at,\n            ):\n",
     "                expected_run_id=_worker_run_id_for(tid),\n                wake_at=wake_at + 1,\n            ):\n",
     "schedule_timed"),
    ("attachment_target",
     ".delete_attachment(args.attachment_id)",
     ".delete_attachment(args.attachment_id - 1)",
     "cli_attach_rm"),
    ("batch_selection_arg",
     ".get_task(task_id)\n            if task is None:\n",
     ".get_task(task_ids[0])\n            if task is None:\n",
     "set_model_batch_refused"),
    ("batch_read_own_connection",
     "kb.SqliteRecordStore(conn).get_task(task_id)\n            if task is None:\n",
     "kb.SqliteRecordStore(kbc.connect()).get_task(task_id)\n            if task is None:\n",
     "set_model_batch_refused"),
)


# ---------------------------------------------------------------------------
# baseline: the adapter calls turned back into the direct calls they replaced
# ---------------------------------------------------------------------------

def _record_targets() -> dict[str, str]:
    """adapter method -> defining module, from the audited ``record`` class."""
    from tests.hermes_cli import kanban_callsite_census as census

    out: dict[str, str] = {}
    for dotted, cls in census.CALLEE_CLASS.items():
        if cls == "record":
            mod, _, fn = dotted.rpartition(".")
            out[fn] = mod
    return out


def baseline_source(src: str) -> tuple[str, int]:
    """``kb.SqliteRecordStore(<h>).<fn>(a, ...)`` -> ``kb.<fn>(<h>, a, ...)`` (a function of
    another module: ``__import__(<mod>).<fn>(<h>, ...)``, imported at call time as before).
    Returns the source and the number of sites rewritten."""
    targets = _record_targets()
    tree = ast.parse(src)
    lines = src.splitlines(keepends=True)
    starts = [0]
    for ln in lines:
        starts.append(starts[-1] + len(ln))

    def off(lineno: int, col: int) -> int:
        return starts[lineno - 1] + len(lines[lineno - 1].encode("utf-8")[:col].decode("utf-8"))

    edits: list[tuple[int, int, str]] = []
    for node in ast.walk(tree):
        fn = node.func if isinstance(node, ast.Call) else None
        if not (isinstance(fn, ast.Attribute) and isinstance(fn.value, ast.Call)):
            continue
        ctor = fn.value
        if not (isinstance(ctor.func, ast.Attribute) and ctor.func.attr == STORE
                and isinstance(ctor.func.value, ast.Name) and ctor.func.value.id == "kb"):
            continue
        assert len(ctor.args) == 1 and not ctor.keywords, ast.unparse(ctor)
        handle = ast.unparse(ctor.args[0])
        mod = targets[fn.attr]
        head = f"kb.{fn.attr}" if mod == "hermes_cli.kanban_db" else (
            f"__import__({mod!r}, fromlist=['_']).{fn.attr}")
        f_start, f_end = off(fn.lineno, fn.col_offset), off(fn.end_lineno, fn.end_col_offset)
        assert src[f_end] == "(", ast.unparse(node)
        edits.append((f_end + 1, f_end + 1, handle + (", " if node.args or node.keywords else "")))
        edits.append((f_start, f_end, head))
    out = src
    for s, e, t in sorted(edits, reverse=True):
        out = out[:s] + t + out[e:]
    assert STORE not in out, "an adapter call the baseline rewrite does not understand"
    return out, len(edits) // 2


# ---------------------------------------------------------------------------
# one arm (subprocess): the oracle with adapter dispatch and connection opens counted
# ---------------------------------------------------------------------------

def _arm_main(argv: list[str]) -> int:
    from tests.hermes_cli import kanban_public_oracle as oracle

    counts = {"opens": 0, "store": []}
    real_run, real_step = oracle.Runner.run, oracle.Runner.run_step

    def run(self):
        from hermes_cli import kanban_db as kb
        from hermes_cli import kanban_db_connect as kbc

        real_open = kbc._sqlite_connect

        def counted_open(*a, **kw):
            counts["opens"] += 1
            return real_open(*a, **kw)

        kbc._sqlite_connect = counted_open
        for name, meth in list(vars(kb.SqliteRecordStore).items()):
            if name.startswith("_") or not callable(meth):
                continue

            def wrapped(self_, *a, __name=name, __meth=meth, **kw):
                counts["store"].append(__name)
                return __meth(self_, *a, **kw)

            setattr(kb.SqliteRecordStore, name, wrapped)
        return real_run(self)

    def run_step(self, step):
        counts["opens"], counts["store"] = 0, []
        got = real_step(self, step)
        got["opens"], got["store"] = counts["opens"], sorted(set(counts["store"]))
        return got

    oracle.Runner.run, oracle.Runner.run_step = run, run_step
    return oracle.main(argv)


# ---------------------------------------------------------------------------
# the test
# ---------------------------------------------------------------------------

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
        [sys.executable, "-m", "tests.hermes_cli.test_kanban_cli_entrypoint_parity", "--out", str(out)],
        cwd=str(REPO), env=env, capture_output=True, text=True, encoding="utf-8", timeout=900,
    )
    assert proc.returncode == 0, f"arm {name} failed rc={proc.returncode}:\n{proc.stderr[-4000:]}"
    return json.loads(out.read_text(encoding="utf-8-sig"))


def _first_divergence(oracle, a: dict, b: dict):
    """The oracle's step comparison plus the per-step count of board connections opened."""
    for sa, sb in zip(a["steps"], b["steps"]):
        for comp in oracle.COMPONENTS:
            if sa[comp] != sb[comp]:
                return sa["id"], comp, oracle._diff_detail(sa[comp], sb[comp])
        if sa["opens"] != sb["opens"]:
            return sa["id"], "opens", f"{sa['opens']} vs {sb['opens']} board connections"
    if len(a["steps"]) != len(b["steps"]):
        return "<end>", "length", f"{len(a['steps'])} vs {len(b['steps'])} steps"
    return None


def _write(tmp_path: Path, name: str, text: str) -> Path:
    dst = tmp_path / "trees" / name / CLI_REL
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_text(text, encoding="utf-8")
    return dst


@pytest.mark.slow_test(180, reason="real-entrypoint subprocesses, about 176 CPU-s; 43.6-44.3 s alone on 4 CPUs; 2 of 13 main push runs ran past 60 s with no assertion failure (t_543a22ca)")
def test_cli_real_entrypoint_parity(tmp_path):
    import pytest

    if not sys.platform.startswith("linux"):
        pytest.skip("the oracle's write trace and dead-claimer steps are measured on linux")
    from tests.hermes_cli import kanban_public_oracle as oracle

    scenario = json.loads(oracle.SCENARIO_PATH.read_text(encoding="utf-8-sig"))
    branch_src = (REPO / CLI_REL).read_text(encoding="utf-8-sig")
    base_src, n_sites = baseline_source(branch_src)
    assert n_sites >= 70, f"only {n_sites} adapter call sites in {CLI_REL}"
    compile(base_src, CLI_REL, "exec")

    jobs: dict[str, dict | None] = {
        "baseline": {"hermes_cli.kanban": str(_write(tmp_path, "baseline", base_src))},
        "branch": None,
    }
    for name, old, new, _first in CALL_SITE_MUTANTS:
        assert branch_src.count(old) == 1, f"mutant {name}: call site not found exactly once: {old!r}"
        jobs[name] = {"hermes_cli.kanban": str(_write(tmp_path, name, branch_src.replace(old, new)))}
    with ThreadPoolExecutor(max_workers=len(jobs)) as pool:
        futures = {name: pool.submit(_arm, tmp_path, name, ov) for name, ov in jobs.items()}
        traces = {name: f.result() for name, f in futures.items()}

    # 1. both arms show every effect the scenario declares (the fixture is valid on each)
    for name in ("baseline", "branch"):
        failures = oracle.check_expectations(traces[name], scenario)
        assert not failures, f"{name}: fixture effects missing:\n" + "\n".join(failures)

    # 2. baseline vs branch: identical output, writes, rows, files and connection opens per step
    div = _first_divergence(oracle, traces["baseline"], traces["branch"])
    assert div is None, f"branch differs from the baseline routing: {div}"

    # 3. the branch really dispatches the CLI's record calls through the adapter
    cli_steps = {s["id"] for s in scenario["steps"] if s["surface"] in ("cli", "cli_child")}
    used = {m for s in traces["branch"]["steps"] if s["id"] in cli_steps for m in s["store"]}
    missing = REQUIRED_CLI_STORE_CALLS - used
    assert not missing, f"CLI steps never reached the adapter for: {sorted(missing)}"

    # 4. a changed adapter call site goes red at the first step it affects, not before
    for name, _old, _new, first in CALL_SITE_MUTANTS:
        div = _first_divergence(oracle, traces["branch"], traces[name])
        assert div is not None, f"mutant {name} went unnoticed"
        assert div[0] == first, f"mutant {name}: first divergence at {div}, expected step {first!r}"


if __name__ == "__main__":
    sys.exit(_arm_main(sys.argv[1:]))
