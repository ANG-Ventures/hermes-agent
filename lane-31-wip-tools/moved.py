import ast,subprocess
g=lambda r,f: subprocess.run(['/usr/bin/git','show',f'{r}:{f}'],capture_output=True,text=True).stdout
def segs(src):
    out={}
    def walk(n,p):
        for c in ast.iter_child_nodes(n):
            if isinstance(c,(ast.FunctionDef,ast.AsyncFunctionDef)): out[p+c.name]=ast.dump(c)
            elif isinstance(c,ast.ClassDef): walk(c,p+c.name+'.')
            elif p=='' and isinstance(c,(ast.Assign,ast.AnnAssign)):
                for x in (c.targets if isinstance(c,ast.Assign) else [c.target]):
                    if isinstance(x,ast.Name): out[x.id]=ast.dump(c)
    walk(ast.parse(src),''); return out
for f in open('../files.txt').read().split():
    b,o,t=[segs(g(r,f)) for r in('2bd378ed1b8','3307790714c3','8868ca718caa')]; m=segs(open(f).read())
    print(f,'| fork-changed, upstream-removed:',[k for k in b if k in o and b[k]!=o[k] and k not in t],
      '| fork-removed, up-kept:',[k for k in b if k not in o and k in t], '| of those present now:',[k for k in b if k not in o and k in m])
    # functions changed by fork, equal to theirs now
    lost=[k for k in b if k in o and k in t and b[k]!=o[k] and b[k]==t[k] and m.get(k)!=o[k]]
    lost2=[k for k in b if k in o and k in t and b[k]!=t[k] and b[k]==o[k] and m.get(k)!=t[k]]
    if lost or lost2: print('   LOST fork',lost,'LOST up',lost2)
