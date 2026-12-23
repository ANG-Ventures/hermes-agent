import ast,os,subprocess,collections,json
files=[f for f in subprocess.run(['/usr/bin/git','ls-files','*.py'],capture_output=True,text=True).stdout.split('\n') if f and os.path.exists(f)]
files+= [f for f in subprocess.run(['/usr/bin/git','ls-files','-o','--exclude-standard','*.py'],capture_output=True,text=True).stdout.split('\n') if f]
mod={}
for f in files:
    m=f[:-3].replace('/','.').removesuffix('.__init__'); mod[m]=f
cache={}
def top(m):
    if m in cache: return cache[m]
    s=set(); star=False
    try: t=ast.parse(open(mod[m]).read())
    except Exception: cache[m]=None; return None
    for n in ast.walk(t):
        if isinstance(n,(ast.FunctionDef,ast.ClassDef,ast.AsyncFunctionDef)): s.add(n.name); star|=n.name=='__getattr__'
        elif isinstance(n,ast.Name) and isinstance(n.ctx,ast.Store): s.add(n.id)
        elif isinstance(n,(ast.Import,ast.ImportFrom)):
            for a in n.names:
                if a.name=='*': star=True
                s.add(a.asname or a.name.split('.')[0])
    cache[m]=None if star else s; return cache[m]
miss=collections.defaultdict(set)
for f in set(files):
    if f.startswith(('tests/','apps/','scripts/','docs/','evals/')): continue
    try: t=ast.parse(open(f).read())
    except Exception as e: print('NOPARSE',f); continue
    pk=f[:-3].replace('/','.').split('.')
    for n in ast.walk(t):
        if isinstance(n,ast.ImportFrom):
            m=n.module or ''
            if n.level:
                base=pk[:-n.level] if not f.endswith('__init__.py') else pk[:-1][:len(pk)-n.level]
                m='.'.join(base+([m] if m else []))
            if m in mod:
                s=top(m)
                if s is None: continue
                for a in n.names:
                    if a.name not in s and f'{m}.{a.name}' not in mod and a.name!='*': miss[(mod[m],a.name)].add(f)
            elif m.split('.')[0] in('agent','tools','gateway','hermes_cli','persistence','session_rules','plugins','cron','hermes_state'): miss[(m,'<module>')].add(f)
for k,v in sorted(miss.items()): print(k,sorted(v)[:4])
