"""Scaffold only: graft every unresolved in-repo import / undefined name, never into lane 12 files."""
import ast,os,subprocess,json,sys
W='/Volumes/fleet-scratch/workspaces/default/t_e4eb0c02/'
src=open(W+'graft.py').read(); ns={'__name__':'x'}; exec(src[:src.index('done=[]')],ns)
show,seg,T,O=ns['show'],ns['seg'],ns['T'],ns['O']
mine=set(open(W+'files.txt').read().split()+open(W+'extra.txt').read().split())
roots=['gateway','agent','hermes_cli','persistence','tools','cron','plugins','approval','terminal_backends','tests/gateway','tests/_fixtures']
def pyfiles():
    for r in roots:
        for d,dd,ff in os.walk(r):
            for f in ff:
                if f.endswith('.py'): yield os.path.join(d,f)
    for f in os.listdir('.'):
        if f.endswith('.py'): yield f
def topnames(tree):
    s=set(); dyn=False
    def w(body):
        nonlocal dyn
        for n in body:
            if isinstance(n,(ast.FunctionDef,ast.AsyncFunctionDef,ast.ClassDef)):
                s.add(n.name); dyn|= n.name=='__getattr__'
            elif isinstance(n,(ast.Import,ast.ImportFrom)):
                for a in n.names:
                    if a.name=='*': dyn=True
                    s.add((a.asname or a.name).split('.')[0])
            else:
                for x in ast.walk(n):
                    if isinstance(x,ast.Name) and isinstance(x.ctx,ast.Store): s.add(x.id)
                    if isinstance(x,ast.Call) and isinstance(x.func,ast.Name) and x.func.id=='globals': dyn=True
                    if isinstance(x,(ast.FunctionDef,ast.ClassDef)): s.add(x.name)
                    if isinstance(x,(ast.Import,ast.ImportFrom)): s.update((a.asname or a.name).split('.')[0] for a in x.names)
        return
    w(tree.body); return s,dyn
def modfile(m):
    p=m.replace('.','/')
    return p+'.py' if os.path.isfile(p+'.py') else (p+'/__init__.py' if os.path.isfile(p+'/__init__.py') else None)
tried=set(); tot=0; nosrc=[]
for rnd in range(6):
    need={}; cache={}
    for f in pyfiles():
        if f.startswith('tests/') and f not in mine and 'conftest' not in f and 'helpers' not in f and '_fixtures' not in f: continue
        try: t=ast.parse(open(f).read())
        except SyntaxError as e: print('syntax',f,e); continue
        for n in ast.walk(t):
            if isinstance(n,ast.ImportFrom) and n.level==0 and n.module:
                mf=modfile(n.module)
                if not mf: continue
                if mf not in cache:
                    try: cache[mf]=topnames(ast.parse(open(mf).read()))
                    except SyntaxError: cache[mf]=(set(),True)
                s,dyn=cache[mf]
                for a in n.names:
                    if a.name!='*' and a.name not in s and not dyn and not modfile(n.module+'.'+a.name) and not os.path.isdir((n.module+'.'+a.name).replace('.','/')): need.setdefault((mf,a.name),f)
    r=subprocess.run(['uvx','ruff@0.15.22','check','--isolated','--select','F821','--output-format','json',*[x for x in roots if not x.startswith('tests')]],capture_output=True,text=True)
    for x in json.loads(r.stdout or '[]'):
        need.setdefault((os.path.relpath(x['filename']),x['message'].split('`')[1]),'undef')
    g=0
    for (mf,n),by in need.items():
        if (mf,n) in tried: continue
        tried.add((mf,n))
        if mf in mine: print('MINE lacks',n,'wanted by',by); continue
        s=seg(show(T,mf),n) or seg(show(O,mf),n)
        if not s and by!='undef':
            for ref in (O,T):
                for h in subprocess.run(['git','grep','-lE',rf'^(async def|def|class) {n}\b|^{n}\b *[:=]',ref[:-1],'--','*.py',':!tests'],capture_output=True,text=True).stdout.split():
                    s=seg(show(ref,h.split(':',1)[1]),n)
                    if s: break
                if s: break
        if not s: nosrc.append((mf,n,by)); continue
        txt=open(mf).read()
        if by=='undef' and s.lstrip().startswith(('from','import')):
            tr=ast.parse(txt); at=max([k.end_lineno for k in tr.body if isinstance(k,ast.ImportFrom) and k.module=='__future__'] or [tr.body[0].end_lineno if isinstance(tr.body[0],ast.Expr) else 0]); L=txt.split('\n'); L[at:at]=[s.rstrip()]; txt='\n'.join(L)
        else: txt=txt+'\n\n'+s
        try: compile(txt,mf,'exec')
        except SyntaxError: nosrc.append((mf,n,'syntax')); continue
        open(mf,'w').write(txt); g+=1
    tot+=g; print('round',rnd,'grafted',g)
    if not g: break
print('total',tot,'no source',len(nosrc))
for x in nosrc: print('  ',x)
