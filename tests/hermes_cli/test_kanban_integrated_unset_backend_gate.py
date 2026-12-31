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

``test_frozen_pre_slice_runtime_differential`` (needs the slice commits in git history)
  FROZEN arm  the checkout's runtime files with the three slice commits' own diffs reverted
              (``git apply -R``), i.e. the pre-slice runtime plus every unrelated later edit;
  POST arm    the checkout. Same comparison as above. Also: the slice commits changed no
              pre-existing test file (the compatibility suites ran untouched). A shallow
              checkout without those commits skips it, saying so; the CI slice that runs
              this file fetches them and sets ``REQUIRE_FROZEN_ENV``, so there it fails.

Approved local exceptions, pinned here (``PINNED_EXCEPTIONS``): none between PRE/FROZEN and
POST at the public surface. The board's init receipt (``kanban_initialization.signature``)
is a sha256 of the store source files ON DISK, so a separate-tree run (pre-slice checkout vs
this one) differs there as it does for any edit of ``kanban_db.py``; the arms here share the
disk files and differ only in the modules they load, so it compares equal.
"""

from __future__ import annotations

import json
import os
import shutil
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

# The slice's runtime commits (S1-B, S1-C1, S1-C2), oldest first, and every test file the five
# slice-1 runtime-repo commits (S1-A, S1-D, S1-B, S1-C1, S1-C2) touched: all slice-owned.
SLICE_RUNTIME_COMMITS = (
    "bbb17bf3774b10b4797017f5394c8e9246477f1c",
    "2f95e1ceb27f09305bfe1f428e00feaa8dd4e1bb",
    "ab0e399b891681f029128db2a5b0607933c73bc6",
)
SLICE_COMMITS = ("7d76e3354bd66a5bf3824066c27433f1d7592221", "305dbc32bb61bbc24b8d266e0129d4d200c895e5",
                 *SLICE_RUNTIME_COMMITS)
# Set by the CI slice that runs this file, after it fetches SLICE_COMMITS and their parents: there the
# frozen differential must run, and missing history fails it instead of skipping it.
REQUIRE_FROZEN_ENV = "KANBAN_FROZEN_DIFFERENTIAL_REQUIRED"
SLICE_OWNED_TESTS = frozenset({
    "tests/hermes_cli/fixtures/kanban_callsite_map.json",
    "tests/hermes_cli/fixtures/kanban_public_oracle_scenario.json",
    "tests/hermes_cli/kanban_callsite_census.py",
    "tests/hermes_cli/kanban_public_oracle.py",
    "tests/hermes_cli/test_kanban_callsite_map.py",
    "tests/hermes_cli/test_kanban_public_lifecycle_oracle.py",
    "tests/scripts/test_check_kanban_board_access.py",
    "tests/hermes_cli/test_kanban_sqlite_seam_contract.py",
    "tests/tools/fixtures/kanban_worker_store_parity_scenario.json",
    "tests/tools/kanban_worker_store_parity.py",
    "tests/tools/test_kanban_worker_store_parity.py",
    "tests/hermes_cli/test_kanban_cli_entrypoint_parity.py",
})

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


# Steps for verbs written after the slice, straight onto the store: there is no pre-slice code to freeze, so the
# frozen arm can only answer "no store". Their own output is not compared; every later step still is.
BORN_ON_THE_STORE = frozenset({"tool_schedule_refused_nothing_wakes_it"})   # kanban_schedule, upstream v0.21.6


def first_divergence(a: dict, b: dict, skip: frozenset = frozenset()):
    for sa, sb in zip(a["steps"], b["steps"]):
        assert sa["id"] == sb["id"], (sa["id"], sb["id"])
        if sa["id"] in skip:
            continue
        for comp in COMPONENTS:
            if sa[comp] != sb[comp]:
                return sa["id"], comp, oracle._diff_detail(sa[comp], sb[comp])
    if len(a["steps"]) != len(b["steps"]):
        return "<end>", "length", f"{len(a['steps'])} vs {len(b['steps'])} steps"
    return None


def _assert_parity(before: dict, after: dict, label: str, overrides: dict, skip: frozenset = frozenset()) -> None:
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
        div = first_divergence(before[scen], after[scen], skip)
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


# ---------------------------------------------------------------------------
# frozen pre-slice runtime (needs history)
# ---------------------------------------------------------------------------

def _git(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(REPO), *args], capture_output=True, text=True, timeout=120)


def _have_commits() -> bool:
    if shutil.which("git") is None:
        return False
    return all(_git("cat-file", "-e", f"{c}^{{commit}}").returncode == 0
               and _git("cat-file", "-e", f"{c}~1^{{commit}}").returncode == 0 for c in SLICE_COMMITS)


def _blob(rev: str, rel: str) -> str | None:
    proc = subprocess.run(["git", "-C", str(REPO), "show", f"{rev}:{rel}"], capture_output=True, timeout=120)
    return proc.stdout.decode("utf-8") if proc.returncode == 0 else None


# Later edits OF a line a slice commit wrote, reviewed one by one: (file, text now, text the commit wrote). The revert
# runs on the commit's text and the later edit is put back, so both arms carry it. When the later edit REMOVED a store
# call the commit routed, a fourth text says what stood there before the commit: the revert turns the third into it.
LATER_LINE_EDITS = (
    # D2 X1: block forwards wait; edit_fields performs the edit; Studio audits include typed pins.
    ("tools/kanban_tools.py",
     '''expected_run_id=_worker_run_id(tid), until=until, wait=args.get("wait"))''',
     '''expected_run_id=_worker_run_id(tid), until=until)'''),
    ("hermes_cli/kanban.py",
     '''            if not typed_attrs and not edit_fields():''',
     '''            ok = kb.SqliteRecordStore(conn).edit_task(
                args.task_id, title=title, body=body,
                result=result, summary=summary, metadata=metadata,
            )
            if not ok:''',
     '''            ok = kb.edit_task(
                conn, args.task_id, title=title, body=body,
                result=result, summary=summary, metadata=metadata,
            )
            if not ok:'''),
    ("hermes_cli/kanban.py",
     '''_ksbp.record_override(conn, task_id, audit.get("studio", args.body), studio_pin_ok''',
     '''_ksbp.record_override(conn, task_id, args.body, studio_pin_ok'''),
    # 918e0da5a97 (D2 P5) moved the Studio-pin check of `kanban edit` into _ksbp.edit_preflight
    ("hermes_cli/kanban.py",
     '''        refusal, studio_pin = _ksbp.edit_preflight(
            body, studio_pin_ok, lambda: kb.SqliteRecordStore(conn).get_task(args.task_id),
            lambda: placement_edit_view(conn, args.task_id),
        )
        why, unknown = _krw.edit_preflight(conn, args.task_id, body, unknown, unknown_ok)
        if refusal or why:
            return _err(f"kanban edit: {refusal or why}", 2)
''',
     '''        if studio_pin:
            # Refuse only an edit that ADDS the pin: a card whose old body is already refused keeps editing (t_5ef4be2f).
            old = kb.SqliteRecordStore(conn).get_task(args.task_id)
            if old is None or _ksbp.verdict(old.body) is not None:
                studio_pin = None
            elif not studio_pin_ok:
                return _err(f"kanban edit: {studio_pin}", 2)
''',
     '''        if studio_pin:
            # Refuse only an edit that ADDS the pin: a card whose old body is already refused keeps editing (t_5ef4be2f).
            old = kb.get_task(conn, args.task_id)
            if old is None or _ksbp.verdict(old.body) is not None:
                studio_pin = None
            elif not studio_pin_ok:
                return _err(f"kanban edit: {studio_pin}", 2)
'''),
    # #2215 writes the send-back comment inside request_changes (human_mirror=), so the separate add_comment is gone
    ("hermes_cli/kanban.py",
     '''            return 1

        print(
            f"Requested changes for {tid}"
''',
     '''            return 1
        if worker_run is None:
            # Human lane: the implementer resumes from the thread, so the
            # verdict lands there as the rework comment (the run summary
            # carries it too).
            _unused_run, session_ref = safe_comment_provenance(tid)
            kb.SqliteRecordStore(conn).add_comment(
                tid, _profile_author(), sendback_body,
                run_id=(
                    held_run if held_run is not None
                    else getattr(kb.SqliteRecordStore(conn).latest_run(tid), "id", None)
                ),
                session_ref=session_ref,
            )
        print(
            f"Requested changes for {tid}"
''',
     '''            return 1
        if worker_run is None:
            # Human lane: the implementer resumes from the thread, so the
            # verdict lands there as the rework comment (the run summary
            # carries it too).
            _unused_run, session_ref = safe_comment_provenance(tid)
            kb.add_comment(
                conn, tid, _profile_author(), sendback_body,
                run_id=(
                    held_run if held_run is not None
                    else getattr(kb.latest_run(conn, tid), "id", None)
                ),
                session_ref=session_ref,
            )
        print(
            f"Requested changes for {tid}"
'''),
    # D3-18 resolves the owned task through Execution immediately above the routed self_task read.
    ("tools/kanban_tools.py", 'self_tid = _owned_worker_task_id()',
     'self_tid = (os.environ.get("HERMES_KANBAN_TASK")\n                    if _is_dispatcher_owned_worker() else None)'),
    # upstream e51a2ebe5cd + 1ef24e4c870 redact a new card's title and body; which store call receives them is unchanged
    ("tools/kanban_tools.py", 'title=_redact(str(title).strip()), body=_redact_opt(args.get("body")),',
     'title=str(title).strip(), body=args.get("body"),'),
    # #2014 strips the model id it compares the stored override with; the store read slice 1 routed, one line up, is
    # unchanged
    ("tools/kanban_tools.py", 'in (model_override.strip(), model_override.strip().partition("/")[2]) else {}),',
     'in (model_override, model_override.partition("/")[2]) else {}),'),
    # #2036 passes `unblock --start-beside` on (and t_b5b165e7 `--expect-waits`) to unblock_task; the line sits right above the store call slice 1 routed,
    # which is unchanged
    ("hermes_cli/kanban.py",
     'expect = {k: getattr(args, k, None) for k in ("expect_block_event", "expect_last_comment", "expect_waits", "start_beside")}',
     'expect = {k: getattr(args, k, None) for k in ("expect_block_event", "expect_last_comment")}'),
    # #2665 lets schedule_task itself refuse a park that nothing wakes, and names the reason. Two rows leave the routed
    # call between them to the revert.
    ("hermes_cli/kanban.py",
     '''            why = ""
            try:
                parked = already or kb.''',
     '''            if not already and not kb.'''),
    ("hermes_cli/kanban.py",
     '''    tid,
                    reason=reason,
                    wait=getattr(args, "wait", None),
                    expected_run_id=_worker_run_id_for(tid),
                    wake_at=wake_at,
                )
            except NothingWakes:
                parked, why = False, ": needs --at, --now, --until or unblock_when: event:<name>"
            if not parked:
''',
     '''tid,
                reason=reason,
                expected_run_id=_worker_run_id_for(tid),
                wake_at=wake_at,
            ):
'''),
)

_MARK = 37  # conflict-marker width; no source line starts with 37 '<', '|', '=' or '>'


def revert_onto(current: str, post: str, pre: str, label: str) -> str:
    """Undo one commit's change of a file (``post`` back to ``pre``) on top of ``current``, keeping later edits.

    A three-way merge, ``git merge-file --diff3`` with the commit's own version as the base. Git calls it a conflict
    when a later edit touches a hunk the commit changed OR only adjoins it: #944 added a guard right above two lines
    slice 1 wrote in tools/kanban_tools.py, and a context-line ``git apply -R`` stopped applying there. The one
    conflict resolved here is a later edit that only ADDED lines around the commit's lines, unchanged: those added
    lines stay where they are, around the reverted lines. Any other conflict fails and names the lines (a later edit
    changed a line the commit wrote, or one next to it): the gate goes red rather than guess a baseline."""
    import tempfile

    with tempfile.TemporaryDirectory() as d:
        files = []
        for name, text in (("current", current), ("post", post), ("pre", pre)):
            (Path(d) / name).write_bytes(text.encode("utf-8"))
            files.append(str(Path(d) / name))
        proc = subprocess.run(["git", "merge-file", "-p", "--diff3", f"--marker-size={_MARK}",
                               "-L", "current", "-L", "post", "-L", "pre", *files], capture_output=True, timeout=60)
    assert 0 <= proc.returncode < 127, f"{label}: git merge-file failed rc={proc.returncode}: {proc.stderr!r}"
    open_, mid_base, mid_theirs, close = (ch * _MARK for ch in "<|=>")
    out: list[str] = []
    part, parts, resolved = None, {}, 0
    for line in proc.stdout.decode("utf-8").splitlines(keepends=True):
        head = line.rstrip("\n").split(" ", 1)[0]
        if head == open_:
            part, parts = "ours", {"ours": [], "base": [], "theirs": []}
        elif part is not None and head == mid_base:
            part = "base"
        elif part is not None and head == mid_theirs:
            part = "theirs"
        elif part is not None and head == close:
            ours, base, theirs = parts["ours"], parts["base"], parts["theirs"]
            at = [i for i in range(len(ours) - len(base) + 1) if base and ours[i:i + len(base)] == base]
            assert len(at) == 1, (f"{label}: a later edit changed lines the commit wrote; no faithful revert:\n"
                                  f"now:\n{''.join(ours)}commit wrote:\n{''.join(base)}before it:\n{''.join(theirs)}")
            out += ours[:at[0]] + theirs + ours[at[0] + len(base):]
            part, resolved = None, resolved + 1
        elif part is not None:
            parts[part].append(line)
        else:
            out.append(line)
    assert part is None, f"{label}: unterminated conflict in git merge-file output"
    assert resolved == proc.returncode, f"{label}: git merge-file reported {proc.returncode} conflicts, parsed {resolved}"
    return "".join(out)


def _frozen_overrides(root: Path) -> dict:
    """The checkout's runtime files with the slice commits' changes reverted, newest first (``revert_onto``)."""
    paths: set[str] = set()
    for c in SLICE_RUNTIME_COMMITS:
        names = _git("diff-tree", "--no-commit-id", "--name-only", "-r", c).stdout.split()
        paths |= {p for p in names if not p.startswith(("tests/", "scripts/", ".github/"))}
    assert paths, "slice commits touched no runtime file"
    for rel in sorted(paths):
        if (REPO / rel).exists():
            _write(root, rel, (REPO / rel).read_text(encoding="utf-8"))
    for c in reversed(SLICE_RUNTIME_COMMITS):
        names = _git("diff-tree", "--no-commit-id", "--name-only", "-r", c).stdout.split()
        for rel in sorted(p for p in names if p in paths):
            post, pre = _blob(c, rel), _blob(f"{c}^", rel)
            assert post is not None, f"{c[:12]} deleted {rel}; a revert would restore it"
            if pre is None:  # added by the slice: not in the frozen tree
                (root / rel).unlink()
                continue
            current = (root / rel).read_text(encoding="utf-8")
            edits = [(now, wrote, (before or [wrote])[0]) for path, now, wrote, *before in LATER_LINE_EDITS
                     if path == rel and wrote in post]
            for now, wrote, _before in edits:
                assert (current.count(now), current.count(wrote)) == (1, 0), f"stale LATER_LINE_EDITS row: {now!r}"
                current = current.replace(now, wrote)
            reverted = revert_onto(current, post, pre, f"{c[:12]} {rel}")
            for now, _wrote, before in edits:
                assert reverted.count(before) == 1, f"{c[:12]} {rel}: the revert lost {before!r}"
                reverted = reverted.replace(before, now)
            # X1 moved the routed edit into edit_fields, outside the original hunk.
            # The pre-adapter arm must still perform that edit, with the same flags.
            if c.startswith("ab0e399b8916") and rel == CLI_REL:
                moved = "return kb.SqliteRecordStore(conn).edit_task("
                assert reverted.count(moved) == 1
                reverted = reverted.replace(moved, "return kb.edit_task(conn,")
            _write(root, rel, reverted)
    out = {}
    # load order matters: a module loaded first imports the CHECKOUT's copy of any module not yet
    # overridden, leaving two copies of it in the process. Leaves first (MODULE_OF order).
    for rel in sorted(paths, key=lambda p: list(MODULE_OF).index(p) if p in MODULE_OF else -1):
        if (root / rel).exists():
            assert rel in MODULE_OF, f"slice runtime file with no module mapping: {rel}"
            out[MODULE_OF[rel]] = str(root / rel)
        else:
            assert rel == "hermes_cli/kanban_backend_setting.py", rel  # added by the slice
    return out


@pytest.mark.platforms("linux")
@pytest.mark.slow_test(240, reason="parallel arm subprocesses, up to ~10 s CPU each; the gate took ~20 s on an idle pool host and 58.8 s on a loaded ci-box, main 48aa5ea4 ran past the 60 s default (run 49306016462); 4x the loaded run (t_202f193d)")
def test_frozen_pre_slice_runtime_differential(tmp_path):
    if not _have_commits():
        why = "slice-1 commits are not in this checkout's history (shallow clone, or no git)"
        if os.environ.get(REQUIRE_FROZEN_ENV) == "1":  # CI fetched them (tests.yml); a skip there is a hole
            pytest.fail(f"{why}, but {REQUIRE_FROZEN_ENV}=1 requires this differential to run")
        pytest.skip(f"{why}; the hermetic gate above still runs")
    for c in SLICE_COMMITS:
        touched = {p for p in _git("diff-tree", "--no-commit-id", "--name-only", "-r", c).stdout.split()
                   if p.startswith("tests/")}
        assert touched <= SLICE_OWNED_TESTS, f"{c[:12]} edited a pre-existing test: {touched - SLICE_OWNED_TESTS}"

    frozen = _frozen_overrides(tmp_path / "frozen")
    jobs = {f"frozen-{scen}": (path, frozen) for scen, path in SCENARIOS.items()}
    traces = _run_arms_with_post(tmp_path, jobs)
    _assert_parity({s: traces[f"frozen-{s}"] for s in SCENARIOS},
                   {s: traces[f"post-{s}"] for s in SCENARIOS}, "frozen", frozen, BORN_ON_THE_STORE)
    assert set(frozen) == set(MODULE_OF.values()), sorted(frozen)


@pytest.mark.platforms("linux")
def test_revert_onto_keeps_adjoining_later_edits_and_refuses_overlap():
    """The frozen baseline's revert (#944 shape): later lines added right next to the commit's lines are kept in
    place, unrelated later edits are kept, and a later edit OF a line the commit wrote fails instead of guessing."""
    if shutil.which("git") is None:
        pytest.skip("git not installed")
    pre = "def f(conn, tid):\n    # gate\n    task = kb.get_task(conn, tid)\n    return task\n"
    post = "def f(conn, tid):\n    # gate\n    store = kb.SqliteRecordStore(conn)\n    task = store.get_task(tid)\n    return task\n"
    later = ("def f(conn, tid):  # see #947\n    # gate\n    refusal = guard(conn, tid)\n    if refusal:\n"
             "        return refusal\n    store = kb.SqliteRecordStore(conn)\n    task = store.get_task(tid)\n"
             "    return task\n")
    assert revert_onto(later, post, pre, "t") == (
        "def f(conn, tid):  # see #947\n    # gate\n    refusal = guard(conn, tid)\n    if refusal:\n"
        "        return refusal\n    task = kb.get_task(conn, tid)\n    return task\n")
    assert revert_onto(post, post, pre, "t") == pre
    assert revert_onto(post + "    # tail\n", post, pre, "t") == pre + "    # tail\n"
    edited = later.replace("store.get_task(tid)", "store.get_task(tid, fresh=True)")
    with pytest.raises(AssertionError, match="changed lines the commit wrote"):
        revert_onto(edited, post, pre, "t")
