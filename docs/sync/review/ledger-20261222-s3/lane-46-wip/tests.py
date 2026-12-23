exec(open('../resolve.py').read().split("for p in sys.argv[1:]")[0])
T='tests/ci/'
C[T+'test_stable_release_commit_threading.py']={3:lambda o,t:t+''.join(l+'\n' for l in o.split('\n')[1:-1])}
C[T+'test_stable_release_graph.py']={1:lambda o,t:t+o.split('\n')[1]+'\n',
 2:lambda o,t:''.join(l+'\n' for l in t.split('\n')[:6])+'    if self_start'+o.split('    if self_start',1)[1]}
C[T+'test_windows_update_crash_oracles.py']={}
C[T+'test_update_ci_routing.py']={
 1:'_REPO_VARS = {"CI_DESKTOP_JOBS": "on"}\n\n\ndef _detect_outputs(lanes: dict[str, bool], event_name: str = "pull_request",\n                    inputs: dict[str, Any] | None = None) -> dict[str, Any]:\n',
 2:'    ctx = {"steps": steps, "github": {"event_name": event_name}, "inputs": inputs or {}, "vars": _REPO_VARS}\n',
 3:lambda o,t:t+'                "vars": _REPO_VARS,\n',
 4:lambda o,t:o.replace("detect=_detect_outputs(lanes, event_name))","detect=_detect_outputs(lanes, event_name),\n                        event_name=event_name)"),
 5:lambda o,t:o+'    assert "e2e-desktop-perf" not in run  # release runs and hand dispatches only\n'}
for f in('stable_release_commit_threading','stable_release_graph','windows_update_crash_oracles','update_ci_routing'): run(T+'test_'+f+'.py')
p=T+'test_update_ci_routing.py'; s=open(p).read()
a='''    elif job == "install-update":  # fork: one leg per journey, the files come from the matrix
        for cell in workflow["jobs"][job]["strategy"]["matrix"]["include"]:
            cell["files"] = cell["files"].replace("tests/e2e", "tests/absent-e2e")
'''
assert a in s; open(p,'w').write(s.replace(a,''))
