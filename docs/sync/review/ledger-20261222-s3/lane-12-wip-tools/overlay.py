"""Scaffold: put other lanes' pushed files (marker-free, in their manifest or new) over the scaffold."""
import json,os,re,subprocess
W='/Volumes/fleet-scratch/workspaces/default/t_e4eb0c02/'
g=lambda *a: subprocess.run(['git',*a],check=True,capture_output=True).stdout
mine=set(open(W+'files.txt').read().split()+open(W+'extra.txt').read().split())
O='3307790714c38b4fbfd7e05aa9ec56c32ab7f6eb'
refs=[r for r in g('for-each-ref','--format=%(refname)','refs/remotes/origin/s3').decode().split() if 'lane-00' not in r and 'lane-12' not in r]
n=0;clash=[];bad=[]
for r in refs:
    for l in g('diff','--no-renames','--name-status',O,r).decode().splitlines():
        s,p=l.split('\t')
        if p.startswith('docs/sync'): continue
        if p in mine: clash.append((r[-10:],p)); continue
        if s=='D':
            if os.path.exists(p): os.remove(p)
            continue
        b=g('show',f'{r}:{p}')
        if re.search(rb'^<<<<<<< ',b,re.M): bad.append(p); continue
        os.makedirs(os.path.dirname(p) or '.',exist_ok=True); open(p,'wb').write(b); n+=1
print('overlaid',n,'clash with mine',clash,'still conflicted',len(bad),bad[:8])
