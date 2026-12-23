import ast,subprocess,sys
def names(src):
    out={}
    def w(n,p):
        for c in ast.iter_child_nodes(n):
            if isinstance(c,(ast.FunctionDef,ast.AsyncFunctionDef,ast.ClassDef)):
                out.setdefault(p+c.name,0);out[p+c.name]+=1
                if isinstance(c,ast.ClassDef): w(c,p+c.name+'.')
            elif isinstance(c,(ast.If,ast.Try)): w(c,p)
            elif p=='' and isinstance(c,(ast.Assign,ast.AnnAssign)):
                for t in (c.targets if isinstance(c,ast.Assign) else [c.target]):
                    if isinstance(t,ast.Name): out.setdefault(t.id,1)
    w(ast.parse(src),'');return out
def show(s,f): 
    r=subprocess.run(['git','show',f':{s}:{f}'],capture_output=True); return r.stdout.decode()
for f in sys.argv[1:]:
    b,o,t=[names(show(s,f)) for s in(1,2,3)]
    try: m=names(open(f).read())
    except SyntaxError as e: print(f,'SYNTAX',e);continue
    print('==',f)
    print('  missing, fork-added :',sorted(k for k in o if k not in b and k not in m))
    print('  missing, up-added   :',sorted(k for k in t if k not in b and k not in m))
    print('  missing, in all     :',sorted(k for k in o if k in b and k in t and k not in m))
    print('  missing, up-deleted :',sorted(k for k in o if k in b and k not in t and k not in m))
    print('  missing, fork-deleted:',sorted(k for k in t if k in b and k not in o and k not in m))
    print('  new                 :',sorted(k for k in m if k not in o and k not in t))
    print('  up-deleted but kept :',sorted(k for k in m if k in b and k not in t))
    print('  dup                 :',sorted(k for k,v in m.items() if v>1 and o.get(k,1)<2 and t.get(k,1)<2))
