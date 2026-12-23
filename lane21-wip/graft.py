# test scaffold only: theirs-hunk merge + append fork top-level names that are missing
import ast,sys,subprocess
def g(i,f): return subprocess.run(['git','show',f':{i}:{f}'],capture_output=True,text=True,check=True).stdout
for f in sys.argv[1:]:
    import tempfile,os
    p=[]
    for i in (2,1,3):
        t=tempfile.NamedTemporaryFile('w',delete=False,suffix='.py'); t.write(g(i,f)); t.close(); p.append(t.name)
    m=None
    for side in ('--theirs','--ours'):
        r=subprocess.run(['git','merge-file','-p',side,'--diff-algorithm=histogram',*p],capture_output=True,text=True).stdout
        try: ast.parse(r); m=r; break
        except SyntaxError: pass
    if m is None: m=g(3,f); side='pure theirs'
    def names(s):
        d={};L=s.split('\n')
        for n in ast.parse(s).body:
            ks=[n.name] if hasattr(n,'name') and not isinstance(n,ast.Import) else [t.id for t in (n.targets if isinstance(n,ast.Assign) else [n.target] if isinstance(n,ast.AnnAssign) else []) if isinstance(t,ast.Name)]
            st=min([n.lineno]+[x.lineno for x in getattr(n,'decorator_list',[])])
            for k in ks: d[k]='\n'.join(L[st-1:n.end_lineno])
        return d
    o,t,b,mm=names(g(2,f)),names(g(3,f)),names(g(1,f)),names(m)
    add=[k for k in o if k not in mm and k not in b]+[k for k in t if k not in mm and k not in b and k not in o]
    def imps(x): return {ast.unparse(n):n for n in ast.parse(x).body if isinstance(n,(ast.Import,ast.ImportFrom)) and getattr(n,'module','')!='__future__'}
    def bound(x): return {(a.asname or a.name).split('.')[0] for n in imps(x).values() for a in n.names}
    have=bound(m); lines=[]
    for src in (g(2,f),g(3,f)):
        for n in imps(src).values():
            for a in n.names:
                nm=(a.asname or a.name).split('.')[0]
                if nm not in have and nm not in names(m):
                    have.add(nm); n2=type(n)(**{k:v for k,v in ast.iter_fields(n)}); n2.names=[a]; lines.append('try:\n    '+ast.unparse(n2)+'\nexcept ImportError: pass')
    if lines:
        T=ast.parse(m).body; k=0
        for n in T:
            if (isinstance(n,ast.Expr) and isinstance(n.value,ast.Constant)) or (isinstance(n,ast.ImportFrom) and n.module=='__future__'): k=n.end_lineno
            else: break
        L=m.split('\n'); m='\n'.join(L[:k]+['# scaffold imports']+lines+L[k:])
    if add: m+='\n\n# scaffold graft\n'+'\n\n'.join(dict.fromkeys((o.get(k) or t[k]) for k in add))+'\n'
    ast.parse(m); open(f,'w').write(m); print(f,side,'grafted',len(add))
