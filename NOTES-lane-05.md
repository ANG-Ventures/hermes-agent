# Parity s3 lane 05 (t_c433a423): WIP notes. Do not carry this file into parity/s3/lane-05.

State: all 14 lane files are resolved (no conflict markers, all py_compile). NO TEST HAS RUN.
`import gateway.run` has not succeeded yet in a scaffolded tree, so nothing here is proven at run time.

## Files resolved (untested)
gateway/slash_commands.py, slash_commands_session.py, slash_commands_model.py, slash_commands_status.py,
slash_commands_goals.py, slash_access.py; hermes_cli/commands.py, commands_platforms.py;
tests/gateway/test_fast_command.py, test_branch_thread_command.py, test_channel_overrides.py,
test_usage_command.py; tests/hermes_cli/test_branch_command.py, test_commands.py

## Files left to resolve
None.

## Work left
1. Get a tree that imports. The brief's scaffold (upstream's side everywhere) fails at gateway/session_execution.py:
   `provider_routing_agent_kwargs` is missing from gateway/run_config_loaders.py (lane 32, fork name).
   Filling the other conflicted gateway files with `git merge-file --ours` got further, then failed in
   gateway/response_filters.py on INTERNAL_NOTIFICATION_DISPLAY_KIND. Mixing sides per file was in progress.
2. Run the 6 lane test files, then tests naming these modules: compress, merge, undo/redo, reset, model, stop,
   status, reasoning, goals. On a 256-thread host limit runs to 16 cores (operator note).
3. Write the /stop test R3-5 asks for (background units and processes keep running), if none covers it.
4. Check the registry rows 17, 18, 19, 20, 26, 50, 57.
5. Write docs/sync/review/ledger-20261222-s3/lane-05.md and lane-05.json (resolved, deleted, extra_edits, followups).
6. One commit on 3307790714c, subject `parity s3 lane 05 (t_c433a423): ...`, pushed as parity/s3/lane-05.

## Decisions to review
- Fork copies in slash_commands.py shadow the mixins with no conflict marker. Removed there: /status, /reasoning,
  _resolve_context_figures, _cleanup_old_agent_for_reset; their fork deltas moved into the status and model mixins.
  Still shadowing on purpose: /undo, /reset, /compress inner, /usage. /model (locked) is also the fork's copy.
- /compress inner keeps the fork's reporting and now uses upstream's _persist_manual_compression, hand_over,
  codex app-server path and viewer notice.
- /usage keeps the fork's multi-subscription block and last-turn card, behind upstream's private_account_usage gate.
- /merge and /branch use self.persistence. /merge lists sessions through /resume's own listing.
- /branch stores _branch_point_len = len(copied rows) after without_projected_orphans, not len(history).
- _undo_tail_suffix reads through persistence and imports private helpers from hermes_undo.py.

## FOLLOWUP for other lanes
- persistence/ usage store (lane 44): needs async-reachable `usage.get_last_turn_usage(session_id)`. Upstream has none.
  Until then /usage silently shows no persisted last-turn card; test_usage_command.py mocks the method.
- gateway/run_config_loaders.py (lane 32): keep `provider_routing_agent_kwargs`.
- gateway/run.py (lane 32): keep _persisted_session_route_identity, _session_model_override_unavailable,
  _persist_session_model_override, _apply_session_model_override_in_memory, _reresolve_model_override_credentials,
  _set_session_model_override, _announce_switch, _resolved_effort_label, _reasoning_effort_label,
  _resolve_fixed_overhead, _resolve_live_session_route, _configured_route_identity, _session_service_tiers_path,
  _mark_user_stopped, _override_target_just_changed.
- gateway/run_agent_cache.py (lane 32): keep _inherit_branch_context_pin, _draining_turns.
- hermes_undo.py (listed in no lane): still built on SessionDB.

## Second run (msa2-2, run 126520), PARKED on operator order. No lane file changed; still NO TEST RUN.
- The merge fingerprint cfc9b604... was reproduced with git 2.53.0.
- ruff F821/E9/F811 on the 14 files: clean. Unused imports (F401) to review against both parents:
  slash_access.py FrozenSet; slash_commands.py Union, clear_model_endpoint_credentials;
  slash_commands_session.py Union, build_session_key; test_fast_command.py patch.
- `import hermes_cli.commands`, `gateway.slash_access` and `hermes_undo` succeed in the scaffolded tree.
- `import gateway.slash_commands`, `gateway.run` and `cli` still fail. The last cause is `_accepts_keyword_argument`
  missing from agent/context_compressor_summary.py in the scaffold. That file is not in this lane; whether lane 05
  itself imports cleanly is still unknown.
- `import tui_gateway.server` fails on `_SCANNING_HOME` in providers/__init__.py (scaffolded file too).

### How to continue
Stage the merge, `git checkout <this branch> -- <the 14 files>`, fetch each other lane's branch as w/<name>
(prefer the final parity/s3/lane-NN over -wip where one exists) and lane-00-prepass as `prepass`, then run the
script below in the tree. It overlays those lanes' files, and for some lanes with no branch it merges both sides,
choosing per hunk. Lanes 32, 39 and 41 had no branch when this run fetched; once they do, retry the imports first.
Env: `uv sync --locked --extra all --group dev --python 3.14` with ~/.hermes-worker/tools/uv-0.13.5-linux-x64/uv.
Then steps 2 to 6 of "Work left" above.

### scaffold2.py (test scaffolding only, never commit its result)
```python
import json,os,subprocess,sys
def g(*a,ok=False):
    r=subprocess.run(["git",*a],capture_output=True)
    if r.returncode and not ok: raise SystemExit((a,r.stderr))
    return r.stdout
m=json.loads(g("show","prepass:docs/sync/review/LANES-20261222-s3.json"))
mine=set(next(l for l in m["lanes"] if l["lane"]=="05")["files"])
owner={f:l["lane"] for l in m["lanes"] for f in l["files"]}
pre,st=m["lane_00"],{}
for r in g("ls-files","-u","-z").decode().split("\0"):
    if r:
        meta,p=r.split("\t",1); st.setdefault(p,set()).add(meta.split()[2])
OURS={"32","39","41","28","31","33","35","36","38","16","20","49","43","45","48","37","07","02"}
n={}
import re,ast
def hybrid(p):
    def mf(*o): return subprocess.run(["git","merge-file","-p",*o,"--diff-algorithm=histogram","/tmp/l05o","/tmp/l05b","/tmp/l05t"],capture_output=True).stdout.decode()
    parts=[[]];mode=None
    for l in mf("--diff3").split("\n"):
        if l.startswith("<<<<<<< "): mode="o";h={"o":[],"b":[],"t":[]};continue
        if mode=="o" and l.startswith("||||||| "): mode="b";continue
        if mode=="b" and l=="=======": mode="t";continue
        if mode=="t" and l.startswith(">>>>>>> "): mode=None; parts+= [h,[]]; continue
        if mode: h[mode].append(l)
        else: parts[-1].append(l)
    imp=lambda x: all(re.match(r"\s*(from \S+ import .*|import .*|[A-Za-z_][\w]*( as \w+)?,.*|\)|\(|#.*|)$",y) for y in x)
    ch={}
    for i,h in enumerate(parts):
        if isinstance(h,dict): ch[i]="u" if (not "".join(h["b"]).strip() or (imp(h["o"]) and imp(h["t"]))) else "o"
    def build():
        out=[]
        for i,h in enumerate(parts):
            if isinstance(h,list): out+=h
            elif ch[i]=="u": out+=h["o"]+[y for y in h["t"] if not(y.strip() and y in h["o"] and imp([y]) and y.strip()!=")")]
            else: out+=h[ch[i]]
        return "\n".join(out)
    def err():
        try: ast.parse(build()); return 0
        except SyntaxError as x: return x.lineno or 1
    for _ in range(3):
        cur=err()
        if not cur: break
        for i in ch:
            for c in "uot":
                old=ch[i]; ch[i]=c; n2=err()
                if n2==0: cur=0; break
                if n2>cur+0 and c!=old and n2>cur: cur=n2
                else: ch[i]=old
            if not cur: break
    r=build()
    if err(): print("fallback theirs",p); r=open("/tmp/l05t").read()
    return r.encode()
for p,s in st.items():
    if p in mine: continue
    if p in pre["resolved"]: b=g("show","prepass:"+p); k="pre"
    elif {"2","3"}<=s:
        if owner.get(p) in OURS and p.endswith(".py") and not p.startswith("tests/") and "1" in s and len(g("show",":3:"+p))>0.3*len(g("show",":2:"+p)):
            for i,x in (("1","b"),("2","o"),("3","t")): open("/tmp/l05"+x,"wb").write(g("show",f":{i}:{p}"))
            b=hybrid(p); k="ours"
        else: b=g("show",":3:"+p); k="up"
    elif s=={"2"}: b=g("show",":2:"+p); k="2"
    else:
        if os.path.exists(p): os.remove(p)
        k="del"; n[k]=n.get(k,0)+1; continue
    n[k]=n.get(k,0)+1
    os.makedirs(os.path.dirname(p) or ".",exist_ok=True); open(p,"wb").write(b)
MARK=(b"<<<<<<< ",b">>>>>>> ")
for br in g("branch","--list","w/*","--format=%(refname:short)").decode().split():
    for line in g("diff","--no-renames","--name-status","3307790714c",br).decode().splitlines():
        s,p=line.split("\t",1)
        if p.startswith("docs/") or "NOTES" in p.upper() or p in mine: continue
        if s=="D":
            if os.path.exists(p): os.remove(p)
            continue
        b=g("show",f"{br}:{p}")
        if any(l.startswith(MARK) for l in b.splitlines()): print("marker",br,p); continue
        os.makedirs(os.path.dirname(p) or ".",exist_ok=True); open(p,"wb").write(b); n["wip"]=n.get("wip",0)+1
print(n)
```

### r.sh (hermetic runner; `r.sh py -c ...` or `r.sh t <test file>`)
```bash
#!/bin/bash
# hermetic runner: r.sh py <args> | r.sh t <pytest args>
W=/Volumes/fleet-scratch/workspaces/default/t_c433a423
R=${TREE:-$W/repo}
mkdir -p "$W/h" "$W/tmp"
cd "$R" || exit 1
E=(env -i HOME="$W/h" PATH="$W/repo/.venv/bin:/usr/local/bin:/usr/bin:/bin" TMPDIR="$W/tmp" LANG=C.UTF-8 TZ=UTC PYTHONPATH="$R" TOKIO_WORKER_THREADS=8)
k=$1; shift
if [ "$k" = py ]; then exec "${E[@]}" "$W/repo/.venv/bin/python" "$@"; fi
exec "${E[@]}" "$W/repo/.venv/bin/python" -m pytest -q -p no:cacheprovider --basetemp="$W/tmp/bt$$" "$@"
```
