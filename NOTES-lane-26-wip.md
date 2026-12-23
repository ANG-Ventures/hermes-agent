# Lane 26 WIP (t_f79c617d): remove this file before the final commit

Base 3307790714c3, theirs 8868ca718caa, fingerprint cfc9b604... matched. Final branch: parity/s3/lane-26 (one commit).

## Files done (all 17, plus extra edit kanban_db_respawn_guard.py): no markers, all compile
hermes_cli: kanban_db_dispatch, kanban_db_respawn_guard, kanban_parser, kanban_pr_acceptance, kanban_db_notify,
kanban_db_workspace, kanban_ops. tools: kanban_tools, kanban_tools_schemas.
tests/hermes_cli: test_kanban_{gateway_restart_handoff,goal_mode,review_lifecycle,review_lifecycle_complete,
worker_spawn_toolsets,cli_dispatch_passthrough,per_profile_cap}, test_signal_handler_kanban_worker (kept, fork side).
tests/tools/test_kanban_tools.py (union).

## Files left: none to resolve. Work left: PROOF and LEDGER
NOT PROVEN. Only test_signal_handler_kanban_worker passed (1). The last run of the other 8 files was red, mostly because
the test tree lacked other lanes' names: hermes_state_guard (167 errors), hermes_state._production_state_roots (24).
Not yet classed, could be ours:
- goal_mode: judge-unreachable tests get 'stopped', want 'paused_judge_unreachable' (fork goal loop is in
  hermes_cli/goals/kanban_loop.py now; no lane owns that file: who carries the fork's loop?). Also judge_goal()
  lacks completion_handoff, cli._goal_loop_run_id is missing (cli.py is lane 10), and
  test_goal_handoff_predicate_is_defined_exactly_once.
- test_kanban_tools: reasoning_effort enum mismatch; KANBAN_GUIDANCE lacks scripts/lib/episode_pager.py.
Then: brief's per-file checks 2-6 (names against both sides, moved_functions, importers, registry rows 47, 63, 79),
the ledger, and the test results.

## Decisions to put in the ledger
- check_respawn_guard, its window and PR URL regex live in kanban_db_respawn_guard.py with the fork's guard body plus
  upstream's _blocker_evidence and infrastructure handling; dispatch re-exports them (kanban_db reads kbd._RESPAWN_*).
- _open_worker_log is kanban_worker_log.open_task_worker_log. Default assignee goes through _kbda.fill_default_assignee.
- Claims pass expect_assignee (upstream) through gated_claim; kanban_db.py (lane 21) must keep that argument.
- resolve_dispatch_caps feeds CLI and daemon; the per-profile dict form is kept. configured_max_in_progress was
  replaced: check its remaining callers and tests.
- _worker_profile_scope keeps bind_home=False (model_policy.py uses it). refuse_unresolved_model is skipped for
  delegation units and native lanes.
- CLI schedule --until is an alias of --at; tool `until` uses kb.parse_wake_at (one wake field).
- Goal turn default text says 20 (fork value). Create redacts title and body (upstream).

## Test setup used
Brief's scaffold.sh 26, then fork-side 3-way merges (git merge-file --ours) of the other lanes' kanban files.
In that tree only: kanban_db.py `from toolsets` -> `from tools.toolsets`, fork side of agent/delegation_context.py,
hermes_cli/gateway_service_owner.py, gateway/session_context.py, and fork-only names appended to agent/redact.py,
agent/error_classifier.py, hermes_cli/goals/manager.py. Next stand-ins needed: hermes_state_guard,
hermes_state._production_state_roots and _default_db_path, model_switch.resolve_model_pair_for_storage.
uv: ~/.hermes-worker/tools/uv-*/uv. Gate: test-gate --local, limited to 16 cores with taskset.

## FOLLOWUPS for other lanes
- lane 21 kanban_db.py: `from toolsets` -> tools.toolsets; `tools.environments.local` -> terminal_backends.local.
- lane 06 KANBAN_OWNER_PID_ENV/_PENDING; lane 11 INSTALL_DISABLED_ENV; lane 34 is_cron_session and
  resolve_current_session_id; lane 35 _POOL_EXHAUSTED_PATTERNS; lane 13 redact_sensitive_json;
  lane 39 goal_judge_available and kanban_handoff_rejection. My files or their callers import these.

## Run 2 (msa2-4, 2026-12-23, parked by the operator)
Files done: the same 17 plus kanban_db_respawn_guard.py; no resolved file changed in run 2. Files left: none.
Still left: class the reds, brief checks 2 to 6, the ledger and manifest, the final single commit.

- Staged merge reproduced again; fingerprint cfc9b604... matches.
- Better test tree than run 1's stand-ins: overlay the other lanes' pushed branches (676 files came from them) and
  use upstream's side only for the rest. This replaces the "Test setup used" section above. Script below. It wants
  ref/lanes.json, ref/unmerged.txt (`git ls-files -u` of the staged merge), the s3 branches fetched as
  refs/remotes/s3/*, and is run in the root of the staged merge. It overlays THIS branch for lane 26.
- hermes_state_guard: upstream moved it to persistence/sqlite/_state/guard.py. Lane 21's wip kanban_db.py and
  tests/conftest.py already import it from there, so nothing in the new tree uses the old name.
- uv 0.13.5 sync --locked --extra all --group dev --python 3.14 works in that tree (seconds on msa2-4).

Tests run in run 2: one file, tests/hermes_cli/test_kanban_per_profile_cap.py: 0 passed, 2 errors at fixture setup.
Class: BLOCKED-BY lane 35 (agent/error_classifier.py is on upstream's side and lacks is_relay_same_route_wait, which
agent/auxiliary_error_policy.py imports). The failing fixture is in tests/conftest.py (_moa_caches_isolated), so
expect the other lane files to stop at the same place. No lane 35 branch existed when I fetched: fetch again, or
append the fork's names for the test tree only. The other 8 files were not run in run 2. The one call took
5 min 03 s of wall time for 0.89 s of tests, so use background calls.

### build.py
```python
"""Fill the staged merge for lane 26: my files from wip/final copy, siblings' wips, else upstream side. Never commit."""
import json,os,subprocess,re,sys
def g(*a): return subprocess.run(["git",*a],check=True,capture_output=True).stdout
P="s3/lane-00-prepass"; B="3307790714c3"
m=json.load(open("../ref/lanes.json")); pre=m["lane_00"]
stages={}
for row in open("../ref/unmerged.txt"):
    meta,path=row.rstrip("\n").split("\t",1); stages.setdefault(path,{})[meta.split()[2]]=meta.split()[1]
MARK=re.compile(rb"^(<{7} |\|{7} |>{7} )",re.M)
sib={}; src={}
for l in m["lanes"]:
    n=l["lane"]; 
    for suf in ("","-wip"):
        ref=f"s3/lane-{n}{suf}"
        if subprocess.run(["git","rev-parse","-q","--verify",ref],capture_output=True).returncode: continue
        for r in g("diff","--name-status","--no-renames",B,ref).decode().splitlines():
            st,p=r.split("\t",1); sib.setdefault(p,(st,ref,n))
        break
owner={f:l["lane"] for l in m["lanes"] for f in l["files"]}
owner.update({f:l["lane"] for l in m["lanes"] for f in l.get("extra_edits",[])})
def put(p,b):
    os.makedirs(os.path.dirname(p) or ".",exist_ok=True); open(p,"wb").write(b)
for path,st in stages.items():
    if path in pre["resolved"]: b=g("show",f"{P}:{path}"); src[path]="prepass"
    elif "2" in st and "3" in st: b=g("cat-file","blob",st["3"]); src[path]="upstream"
    elif set(st)=={"2"}: b=g("cat-file","blob",st["2"]); src[path]="fork"
    else:
        if os.path.exists(path): os.remove(path)
        src[path]="deleted"; continue
    put(path,b)
for p,(s,ref,n) in sib.items():
    if n=="00" or p.startswith("docs/sync/review") or "NOTES" in p: continue
    if s=="D":
        if os.path.exists(p): os.remove(p)
        src[p]=f"lane{n}:deleted"; continue
    b=g("show",f"{ref}:{p}")
    if MARK.search(b): src[p]=src.get(p,"?")+f"(lane{n} has markers)"; continue
    put(p,b); src[p]=f"lane{n}"
json.dump(src,open("../ref/src.json","w"),indent=0)
json.dump(owner,open("../ref/owner.json","w"),indent=0)
from collections import Counter
print(Counter(re.sub(r"\d+","N",v) for v in src.values()))
print([ (p,v) for p,v in src.items() if "markers" in v][:40])
```

### t.sh <tree> <test file>
```bash
#!/bin/bash
# usage: t.sh <treedir> <files...>; one gated invocation, sandbox HOME, 16 cores
T=$1; shift; cd $T
S=$(mktemp -d /Volumes/fleet-scratch/workspaces/default/t_f79c617d/home.XXXX); trap 'rm -rf -- "$S"' EXIT
export TEST_GATE_NO_CACHE=1
unset HERMES_HOME
for v in $(env | grep -oE '^HERMES_[A-Z_]+' ); do unset $v; done
~/.hermes/scripts/test-gate --local env HOME="$S" taskset -c 0-15 "$T/.venv/bin/python" -m pytest -q -p no:cacheprovider --tb=short -rfE "$@"
echo rc=$?
```
