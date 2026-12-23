import ast,subprocess,sys
def names(src):
    t=ast.parse(src); out=set(); dup=[]
    def walk(n,p):
        seen=set()
        for c in ast.iter_child_nodes(n):
            if isinstance(c,(ast.FunctionDef,ast.AsyncFunctionDef,ast.ClassDef)):
                q=p+c.name
                if q in seen and not c.decorator_list: dup.append(q)
                seen.add(q); out.add(q)
                if isinstance(c,ast.ClassDef): walk(c,q+'.')
            elif p=='' and isinstance(c,(ast.Assign,ast.AnnAssign)):
                for x in (c.targets if isinstance(c,ast.Assign) else [c.target]):
                    if isinstance(x,ast.Name): out.add(x.id)
    walk(t,''); return out,dup
g=lambda r,f: subprocess.run(['/usr/bin/git','show',f'{r}:{f}'],capture_output=True,text=True).stdout
for f in open('../files.txt').read().split():
    m,d=names(open(f).read()); b,_=names(g('2bd378ed1b8',f)); o,_=names(g('3307790714c3',f)); t,_=names(g('8868ca718caa',f))
    print(f,'dup',d); print('  fork-only missing', sorted((o-b)-m)); print('  up-only missing', sorted((t-b)-m)); print('  base kept by both, missing', sorted((b&o&t)-m)); print('  up-deleted but present', sorted(((b-t)&m))[:30])
    print('  up-deleted and gone', sorted((b&o)-t-m)[:30])
