import ast,subprocess,sys
def g(p): return subprocess.run(['git','show','3307790714c3:'+p],capture_output=True,text=True).stdout
def names(body):
    r={}
    for n in body:
        if isinstance(n,(ast.FunctionDef,ast.ClassDef,ast.AsyncFunctionDef)): r[n.name]=n
        elif isinstance(n,ast.Assign):
            for t in n.targets:
                if isinstance(t,ast.Name): r[t.id]=n
        elif isinstance(n,ast.AnnAssign) and isinstance(n.target,ast.Name): r[n.target.id]=n
    return r
def seg(f,n):
    L=f.split('\n'); st=min([n.lineno]+[d.lineno for d in getattr(n,'decorator_list',[])])
    return '\n'.join(L[st-1:n.end_lineno])
for p in sys.argv[1:]:
    p,_,only=p.partition(':'); only=[x for x in only.split(',') if x]
    f=g(p);u=open(p).read(); a,b=names(ast.parse(f).body),names(ast.parse(u).body)
    out=u
    miss=[k for k in a if k not in b and (not only or k in only)]
    out+='\n\n'+'\n\n'.join(seg(f,a[k]) for k in miss)+'\n'
    for o in only:
        if '.' in o:
            c,m=o.split('.'); src=seg(f,names(a[c].body)[m]); cn=b[c]
            L=out.split('\n'); L.insert(cn.end_lineno,src); out='\n'.join(L); miss.append(o)
    print(p,miss); open(p,'w').write(out)
