"""Scaffold: other lanes' conflicted files. gateway/, tests/gateway: fork text inside the conflict hunks when that
compiles, else upstream's; everything else upstream's side (as the brief's scaffold.sh)."""
import json,os,re,subprocess
W='/Volumes/fleet-scratch/workspaces/default/t_e4eb0c02/'
g=lambda *a: subprocess.run(['git',*a],check=True,capture_output=True).stdout
m=json.load(open(W+'lanes.json')); mine=set(open(W+'files.txt').read().split())
pre=m['lane_00']; st={}
for row in g('ls-files','-u','-z').decode().split('\0'):
    if row:
        meta,p=row.split('\t',1); st.setdefault(p,set()).add(meta.split()[2])
H=re.compile(rb'<<<<<<< [^\n]*\n(.*?)(?:\|\|\|\|\|\|\| [^\n]*\n.*?)?^=======\n(.*?)^>>>>>>> [^\n]*\n',re.S|re.M)
hyb=[];thr=[]
for p,s in st.items():
    if p in mine: continue
    if p in pre['resolved']: blob=g('show','origin/s3pre:'+p)
    elif {'2','3'}<=s:
        blob=g('show',':3:'+p)
        if p.startswith(('gateway/','tests/gateway/')) and p.endswith('.py') and '1' in s:
            h=H.sub(lambda x:x.group(1),open(p,'rb').read())
            try: compile(h,p,'exec'); blob=h; hyb.append(p)
            except SyntaxError: thr.append(p)
    elif s=={'2'}: blob=g('show',':2:'+p)
    else:
        if os.path.exists(p): os.remove(p)
        continue
    open(p,'wb').write(blob)
print('hybrid',len(hyb),'upstream-because-hybrid-broke',thr)
def patch(path,have,old,new):
    s=open(path,encoding='utf-8').read()
    if have not in s: open(path,'w',encoding='utf-8').write(s.replace(old,old+new,1) if old else s+new)
line='from hermes_cli.auth_plugin_providers import HomeScopedRegistry  # mirrored rows are read per home\n'
patch('hermes_cli/auth.py','insert_after',line,'HomeScopedRegistry.insert_after = lambda self, after, row: self.__setitem__(row.id, row)\n')
path='tui_gateway/contracts/registry.py'; s=open(path,encoding='utf-8').read()
open(path,'w',encoding='utf-8').write(s.replace('_declare(CANONICAL_NAMESPACES, entry)','_declare(CANONICAL_NAMESPACES, entry, sys._getframe(1).f_globals)'))
