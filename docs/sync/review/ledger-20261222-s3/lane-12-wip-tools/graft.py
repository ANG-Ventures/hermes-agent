"""Test scaffold only: graft missing top-level names from the other side into hybrid files until targets import."""
import subprocess,re,sys,os,ast
W='/Volumes/fleet-scratch/workspaces/default/t_e4eb0c02/'
T='8868ca718caa:'; O='3307790714c3:'
code="import importlib,sys\nfor m in sys.argv[1:]: importlib.import_module(m)"
show=lambda ref,f: subprocess.run(['git','show',ref+f],capture_output=True,text=True).stdout
def seg(src,name):
    if not src: return None
    for n in ast.parse(src).body:
        nm=[]
        if isinstance(n,(ast.FunctionDef,ast.AsyncFunctionDef,ast.ClassDef)): nm=[n.name]
        elif isinstance(n,ast.Assign): nm=[t.id for t in n.targets if isinstance(t,ast.Name)]
        elif isinstance(n,ast.AnnAssign) and isinstance(n.target,ast.Name): nm=[n.target.id]
        elif isinstance(n,(ast.Import,ast.ImportFrom)):
            for a in n.names:
                if (a.asname or a.name)==name:
                    return (f'from {"."*n.level}{n.module or ""} import {a.name}'+(f' as {a.asname}' if a.asname else '')+'\n') if isinstance(n,ast.ImportFrom) else f'import {a.name}'+(f' as {a.asname}' if a.asname else '')+'\n'
        if name in nm:
            st=min([d.lineno for d in getattr(n,'decorator_list',[])]+[n.lineno])
            return '\n'.join(src.split('\n')[st-1:n.end_lineno])+'\n'
done=[]
mine=set(open(W+'files.txt').read().split()+open(W+'extra.txt').read().split()); swapped=set()
for _ in range(60):
    r=subprocess.run(['.venv/bin/python','-c',code,*sys.argv[1:]],capture_output=True,text=True)
    if r.returncode==0: print('imports ok; grafts:',len(done),done); break
    m=re.search(r"cannot import name '(\w+)' from '([\w.]+)'",r.stderr); n=re.search(r"NameError: name '(\w+)' is not defined",r.stderr)
    if m:
        name=m[1]; f=m[2].replace('.','/')+'.py'
        if not os.path.exists(f): f=m[2].replace('.','/')+'/__init__.py'
        s=seg(show(T,f),name) or seg(show(O,f),name)
        if not s or (f,name) in done: print('STUCK',r.stderr[-900:]); break
        open(f,'a').write('\n\n'+s); done.append((f,name)); continue
    if n:
        fs=re.findall(r'File "'+re.escape(os.getcwd())+r'/([^"]+)", line (\d+)',r.stderr); f,ln=fs[-1]; name=n[1]; ln=int(ln)
        s=seg(show(T,f),name) or seg(show(O,f),name) or (f'import {name}\n' if name in sys.stdlib_module_names else None)
        if not s or (f,name) in done: print('STUCK',r.stderr[-900:]); break
        src=open(f).read(); L=src.split('\n')
        top=[min([d.lineno for d in getattr(x,'decorator_list',[])]+[x.lineno]) for x in ast.parse(src).body if x.lineno<=ln and x.end_lineno>=ln]
        at=(top[0] if top else ln)-1
        open(f,'w').write('\n'.join(L[:at]+s.rstrip('\n').split('\n')+L[at:])); done.append((f,name)); continue
    fs=re.findall(r'File "'+re.escape(os.getcwd())+r'/([^"]+)", line (\d+)',r.stderr)
    for f,_l in reversed(fs):
        up=show(T,f)
        if f in mine or f in swapped or f=='gateway/run.py' or not up or up==open(f).read(): continue
        open(f,'w').write(up); swapped.add(f); print('swap',f,r.stderr.strip().split('\n')[-1][:150]); break
    else:
        print('STUCK',r.stderr[-1200:]); break
