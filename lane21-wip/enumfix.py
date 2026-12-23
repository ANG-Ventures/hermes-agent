import ast,subprocess
def g(i,f): return subprocess.run(['git','show',f':{i}:{f}'],capture_output=True,text=True).stdout
f='agent/error_classifier.py'
def mem(s):
    for n in ast.parse(s).body:
        if isinstance(n,ast.ClassDef) and n.name=='FailoverReason': return n,{t.id:ast.unparse(x) for x in n.body if isinstance(x,ast.Assign) for t in x.targets}
s=open(f).read(); n,m=mem(s); _,t=mem(g(3,f)); add=[v for k,v in t.items() if k not in m]
L=s.split('\n'); L[n.end_lineno:n.end_lineno]=['    '+a for a in add]; open(f,'w').write('\n'.join(L)); print(add)
