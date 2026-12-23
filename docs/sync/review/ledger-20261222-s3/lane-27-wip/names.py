import ast,subprocess,collections,glob,os
def show(r,p):
    q=subprocess.run(['git','show',f'{r}:{p}'],capture_output=True,text=True); return q.stdout if q.returncode==0 else ''
def names(s):
    out=[]
    def w(body,pre):
        for n in body:
            if isinstance(n,(ast.FunctionDef,ast.AsyncFunctionDef,ast.ClassDef)):
                out.append(pre+n.name)
                if isinstance(n,ast.ClassDef): w(n.body,pre+n.name+'.')
            elif isinstance(n,ast.Assign):
                for t in n.targets:
                    for x in ast.walk(t):
                        if isinstance(x,ast.Name) and isinstance(x.ctx,ast.Store): out.append(pre+x.id)
            elif isinstance(n,ast.AnnAssign) and isinstance(n.target,ast.Name): out.append(pre+n.target.id)
    w(ast.parse(s).body,''); return out
F='3307790714c3';T='8868ca718caa';O='../out/'
pairs=[('tools/process_registry.py','terminal_backends/process_registry.py'),('tools/terminal_tool_background.py',)*2,('tools/process_registry_checkpoint.py','terminal_backends/process_registry_checkpoint.py'),
('tools/process_registry_wait_policy.py',)*2,('','tools/process_registry_handoff.py'),('','tools/process_manage_tool.py'),('','terminal_backends/process_registry_wait.py'),('','gateway/systemd_scope.py')]
pairs+=[(f.strip(),)*2 for f in open('../ref/mytests.txt')]+[('tests/tools/test_process_wait_auto_notify.py',)*2,('tests/tools/test_terminal_watcher_arming.py',)*2]
everything=set()
for f in subprocess.run(['git','ls-files','terminal_backends','gateway/systemd_scope.py','tools','agent/completion_notices'],capture_output=True,text=True).stdout.split():
    if f.endswith('.py'):
        p=O+f if os.path.exists(O+f) else f
        if os.path.exists(p):
            for n in names(open(p).read()): everything.add(n.split('.')[-1])
for old,new in pairs:
    if old.startswith('tests'): base='2bd378ed1b8d'
    m=names(open(O+new).read()); c=collections.Counter(m); dup=[k for k,v in c.items() if v>1]
    f=set(names(show(F,old))) if old else set(); t=set(names(show(T,new)))
    print(new,'| fork-only lost:',[(n,'elsewhere' if n.split('.')[-1] in everything else 'GONE') for n in sorted(f-set(m)) if n not in t],'| upstream lost:',sorted(t-set(m)),'| dup:',dup)
